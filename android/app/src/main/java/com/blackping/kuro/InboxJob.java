package com.blackping.kuro;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.util.Log;
import android.webkit.CookieManager;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.HashSet;
import java.util.Set;

/**
 * Every ~15 minutes (Android's minimum), ask kuro-chat for unread messages and show a notification
 * for each new one. Uses the WebView's sign-in cookie, so it only works after signing in once.
 */
public class InboxJob extends JobService {
    static final int JOB_ID = 1;
    static final String CHANNEL = "messages";
    static final String TAG = "KuroInbox";

    static void schedule(Context context) {
        JobInfo job = new JobInfo.Builder(JOB_ID, new ComponentName(context, InboxJob.class))
                .setPeriodic(15 * 60 * 1000L)
                .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                .setPersisted(true)  // survives a phone restart (RECEIVE_BOOT_COMPLETED)
                .build();
        context.getSystemService(JobScheduler.class).schedule(job);
    }

    @Override public boolean onStartJob(JobParameters params) {
        new Thread(() -> {
            try { check(); } catch (Exception e) { Log.w(TAG, "inbox check failed", e); }
            jobFinished(params, false);
        }).start();
        return true;
    }

    @Override public boolean onStopJob(JobParameters params) { return true; }

    void check() throws Exception {
        SharedPreferences prefs = getSharedPreferences("kuro", MODE_PRIVATE);
        String base = prefs.getString("url", MainActivity.DEFAULT_URL);
        String cookie = CookieManager.getInstance().getCookie(base);
        if (cookie == null || !cookie.contains("kuro_session")) return;  // not signed in yet

        HttpURLConnection http = (HttpURLConnection) new URL(base + "api/inbox?unread=1").openConnection();
        http.setConnectTimeout(10000);
        http.setReadTimeout(15000);
        http.setRequestProperty("Cookie", cookie);
        if (http.getResponseCode() != 200) return;  // signed out, or the Jetson is off
        JSONArray messages = new JSONArray(read(http.getInputStream()));

        // The first check after install only remembers what is already there, so old messages don't all pop up.
        boolean first = !prefs.contains("notified");
        Set<String> notified = new HashSet<>(prefs.getStringSet("notified", new HashSet<>()));
        NotificationManager nm = getSystemService(NotificationManager.class);
        nm.createNotificationChannel(new NotificationChannel(CHANNEL, "Messages from Kuro", NotificationManager.IMPORTANCE_DEFAULT));
        PendingIntent open = PendingIntent.getActivity(this, 0, new Intent(this, MainActivity.class), PendingIntent.FLAG_IMMUTABLE);
        for (int i = 0; i < messages.length(); i++) {
            JSONObject m = messages.getJSONObject(i);
            String id = m.getString("id");
            if (!notified.add(id) || first) continue;
            String from = m.optString("from_name", "Kuro");
            nm.notify(id.hashCode(), new Notification.Builder(this, CHANNEL)
                    .setSmallIcon(R.drawable.ic_launcher_foreground)
                    .setContentTitle("Kuro".equals(from) ? "From Kuro" : "From " + from)
                    .setContentText(m.getString("text"))
                    .setStyle(new Notification.BigTextStyle().bigText(m.getString("text")))
                    .setContentIntent(open)
                    .setAutoCancel(true)
                    .build());
        }
        if (notified.size() > 300) notified.clear();  // ids are only ever compared with unread ones
        prefs.edit().putStringSet("notified", notified).apply();
    }

    static String read(InputStream in) throws Exception {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        byte[] buf = new byte[8192];
        for (int n; (n = in.read(buf)) > 0; ) out.write(buf, 0, n);
        return out.toString("UTF-8");
    }
}
