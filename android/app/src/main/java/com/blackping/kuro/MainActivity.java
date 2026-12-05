package com.blackping.kuro;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.Insets;
import android.media.MediaRecorder;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.text.InputType;
import android.util.Base64;
import android.util.Log;
import android.view.Gravity;
import android.view.View;
import android.view.WindowInsets;
import android.webkit.ConsoleMessage;
import android.webkit.CookieManager;
import android.webkit.JavascriptInterface;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;

import java.io.File;
import java.nio.file.Files;

/** Kuro Command Chat: a WebView of the kuro-chat server on the Jetson, plus a native microphone. */
public class MainActivity extends Activity {
    // Dev server on the laptop via Tailscale Funnel. Change it in the app (server address) to use the Jetson later.
    static final String DEFAULT_URL = "https://kuro-dev.tail2a54c.ts.net/";
    static final String TAG = "KuroChat";
    static final int MIC_REQUEST = 1, NOTIFY_REQUEST = 2;

    SharedPreferences prefs;
    WebView web;
    LinearLayout errorView;
    TextView errorTitle, errorText;
    Button retryButton;
    boolean mainFrameFailed;
    MediaRecorder recorder;
    File recording;

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        prefs = getSharedPreferences("kuro", MODE_PRIVATE);
        try {
            InboxJob.schedule(this);  // background check for messages addressed to whoever signed in here
        } catch (RuntimeException e) {
            Log.e(TAG, "inbox job not scheduled; the app works without notifications", e);
        }
        if ((getApplicationInfo().flags & ApplicationInfo.FLAG_DEBUGGABLE) != 0) WebView.setWebContentsDebuggingEnabled(true);

        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.parseColor("#ecfbfd"));
        web = new WebView(this);
        root.addView(web);
        errorView = buildErrorView();
        root.addView(errorView);
        setContentView(root);

        // targetSdk 35 draws edge to edge on Android 15+: keep the page clear of the bars and the keyboard.
        if (Build.VERSION.SDK_INT >= 35) {
            root.setOnApplyWindowInsetsListener((v, insets) -> {
                Insets i = insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.ime() | WindowInsets.Type.displayCutout());
                v.setPadding(i.left, i.top, i.right, i.bottom);
                return WindowInsets.CONSUMED;
            });
        }

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setUserAgentString(s.getUserAgentString() + " KuroApp");
        web.addJavascriptInterface(new Bridge(), "KuroAndroid");
        web.setWebChromeClient(new WebChromeClient() {
            @Override public boolean onConsoleMessage(ConsoleMessage m) {
                Log.d(TAG, "console: " + m.message() + " @" + m.sourceId() + ":" + m.lineNumber());
                return true;
            }
        });
        web.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest req) {
                Uri u = req.getUrl(), home = Uri.parse(serverUrl());
                if (eq(u.getHost(), home.getHost()) && u.getPort() == home.getPort()) return false;
                try { startActivity(new Intent(Intent.ACTION_VIEW, u)); } catch (Exception ignored) { }
                return true;  // other sites open in the browser, not inside the app
            }
            @Override public void onPageFinished(WebView view, String url) {
                if (!mainFrameFailed) errorView.setVisibility(View.GONE);
            }
            @Override public void onReceivedError(WebView view, WebResourceRequest req, WebResourceError err) {
                if (req.isForMainFrame()) showError(String.valueOf(err.getDescription()));
            }
            @Override public boolean onRenderProcessGone(WebView view, android.webkit.RenderProcessGoneDetail detail) {
                Log.e(TAG, "WebView renderer gone, crashed=" + detail.didCrash());
                recreate();  // a fresh WebView instead of the whole app dying
                return true;
            }
            @Override public void onReceivedHttpError(WebView view, WebResourceRequest req, WebResourceResponse resp) {
                if (req.isForMainFrame()) showError("The server answered " + resp.getStatusCode() + " " + resp.getReasonPhrase());
            }
        });

        if (saved != null && web.restoreState(saved) != null) return;
        reload();
    }

    static boolean eq(String a, String b) { return a == null ? b == null : a.equalsIgnoreCase(b); }

    String serverUrl() { return prefs.getString("url", DEFAULT_URL); }

    LinearLayout buildErrorView() {
        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setGravity(Gravity.CENTER);
        box.setBackgroundColor(Color.parseColor("#ecfbfd"));
        int pad = dp(32);
        box.setPadding(pad, pad, pad, pad);
        box.setVisibility(View.GONE);
        box.setClickable(true);  // keep taps off the blank WebView behind it

        errorTitle = new TextView(this);
        errorTitle.setTextSize(24);
        errorTitle.setTextColor(Color.parseColor("#1d2b4f"));
        errorTitle.setGravity(Gravity.CENTER);
        box.addView(errorTitle);

        errorText = new TextView(this);
        errorText.setTextSize(15);
        errorText.setTextColor(Color.parseColor("#46557a"));
        errorText.setGravity(Gravity.CENTER);
        errorText.setPadding(0, dp(12), 0, dp(24));
        box.addView(errorText);

        retryButton = pill("Try again", "#d9506f", Color.WHITE);
        retryButton.setOnClickListener(v -> reload());
        box.addView(retryButton, pillParams());
        Button change = pill("Change server", "#ffffff", Color.parseColor("#1d2b4f"));
        change.setOnClickListener(v -> showServerDialog());
        box.addView(change, pillParams());
        return box;
    }

    Button pill(String text, String bg, int fg) {
        Button b = new Button(this);
        b.setText(text);
        b.setAllCaps(false);
        b.setTextSize(16);
        b.setTextColor(fg);
        android.graphics.drawable.GradientDrawable d = new android.graphics.drawable.GradientDrawable();
        d.setColor(Color.parseColor(bg));
        d.setCornerRadius(dp(28));
        d.setStroke(dp(1), Color.parseColor("#d4ecef"));
        b.setBackground(d);
        b.setStateListAnimator(null);
        return b;
    }

    LinearLayout.LayoutParams pillParams() {
        LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(dp(240), dp(52));
        p.topMargin = dp(12);
        return p;
    }

    void showConnecting() {
        mainFrameFailed = false;
        errorTitle.setText("Connecting to Kuro…");
        errorText.setText(serverUrl());
        retryButton.setVisibility(View.GONE);
        errorView.setVisibility(View.VISIBLE);
    }

    void showError(String why) {
        mainFrameFailed = true;
        errorTitle.setText("Can't reach Kuro");
        retryButton.setVisibility(View.VISIBLE);
        errorText.setText(why + "\n\nServer: " + serverUrl() + "\nCheck that Tailscale is connected on this phone and kuro-chat is running on the Jetson.");
        errorView.setVisibility(View.VISIBLE);
    }

    void reload() {
        showConnecting();
        web.loadUrl(serverUrl());
    }

    void showServerDialog() {
        EditText field = new EditText(this);
        field.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        field.setText(serverUrl());
        field.setSelectAllOnFocus(true);
        FrameLayout wrap = new FrameLayout(this);
        wrap.setPadding(dp(20), dp(8), dp(20), 0);
        wrap.addView(field);
        new AlertDialog.Builder(this)
            .setTitle("Kuro server address")
            .setMessage("The kuro-chat address on the Jetson, for example " + DEFAULT_URL)
            .setView(wrap)
            .setPositiveButton("Save", (d, w) -> {
                String url = normalize(field.getText().toString());
                if (url != null) { prefs.edit().putString("url", url).apply(); reload(); }
            })
            .setNeutralButton("Default", (d, w) -> { prefs.edit().remove("url").apply(); reload(); })
            .setNegativeButton("Cancel", null)
            .show();
    }

    /** Adds http:// and a trailing slash, so the page's relative api/ paths resolve under it. */
    static String normalize(String raw) {
        String url = raw.trim();
        if (url.isEmpty()) return null;
        if (!url.matches("(?i)^https?://.*")) url = "http://" + url;
        if (!url.endsWith("/")) url += "/";
        return url;
    }

    int dp(int v) { return Math.round(v * getResources().getDisplayMetrics().density); }

    @Override
    public void onBackPressed() {
        if (errorView.getVisibility() == View.VISIBLE) { finish(); return; }
        // The page closes its own drawer, dialog or status page first.
        web.evaluateJavascript("window.kuroBack ? window.kuroBack() : false", r -> {
            if ("true".equals(r)) return;
            if (web.canGoBack()) web.goBack(); else finish();
        });
    }

    @Override protected void onSaveInstanceState(Bundle out) { super.onSaveInstanceState(out); web.saveState(out); }
    @Override protected void onResume() { super.onResume(); web.onResume(); }
    @Override protected void onPause() { stopRecorder(); web.onPause(); super.onPause(); }
    @Override protected void onDestroy() { stopRecorder(); web.destroy(); super.onDestroy(); }

    @Override
    public void onRequestPermissionsResult(int code, String[] perms, int[] results) {
        if (code != MIC_REQUEST) return;  // NOTIFY_REQUEST needs no follow-up
        boolean ok = results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED;
        web.evaluateJavascript("window.kuroMicPermission && window.kuroMicPermission(" + ok + ")", null);
    }

    void stopRecorder() {
        if (recorder == null) return;
        try { recorder.stop(); } catch (RuntimeException ignored) { }  // stop() throws if nothing was recorded
        recorder.release();
        recorder = null;
    }

    /** window.KuroAndroid in the page. The page falls back to the browser mic when this is missing. */
    class Bridge {
        /** "" when recording started, "permission" when the user was asked for the mic, else an error. */
        @JavascriptInterface public String startRecording() {
            if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                runOnUiThread(() -> requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, MIC_REQUEST));
                return "permission";
            }
            try {
                stopRecorder();
                recording = new File(getCacheDir(), "voice.m4a");
                recorder = Build.VERSION.SDK_INT >= 31 ? new MediaRecorder(MainActivity.this) : new MediaRecorder();
                recorder.setAudioSource(MediaRecorder.AudioSource.MIC);
                recorder.setOutputFormat(MediaRecorder.OutputFormat.MPEG_4);
                recorder.setAudioEncoder(MediaRecorder.AudioEncoder.AAC);
                recorder.setAudioChannels(1);
                recorder.setAudioSamplingRate(16000);
                recorder.setAudioEncodingBitRate(48000);
                recorder.setOutputFile(recording.getAbsolutePath());
                recorder.prepare();
                recorder.start();
                return "";
            } catch (Exception e) {
                Log.e(TAG, "mic", e);
                if (recorder != null) { recorder.release(); recorder = null; }
                return "Microphone error: " + e.getMessage();
            }
        }

        /** The recording as base64 audio/mp4, or "" if there was none. */
        @JavascriptInterface public String stopRecording() {
            if (recorder == null) return "";
            stopRecorder();
            try {
                byte[] bytes = Files.readAllBytes(recording.toPath());
                recording.delete();
                return Base64.encodeToString(bytes, Base64.NO_WRAP);
            } catch (Exception e) {
                Log.e(TAG, "mic read", e);
                return "";
            }
        }

        @JavascriptInterface public void openSettings() { runOnUiThread(MainActivity.this::showServerDialog); }

        /** After sign-in: save the cookie now so the background inbox check can use it, and ask to notify. */
        @JavascriptInterface public void signedIn() {
            CookieManager.getInstance().flush();
            if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission("android.permission.POST_NOTIFICATIONS") != PackageManager.PERMISSION_GRANTED)
                runOnUiThread(() -> requestPermissions(new String[]{"android.permission.POST_NOTIFICATIONS"}, NOTIFY_REQUEST));
        }
    }
}
