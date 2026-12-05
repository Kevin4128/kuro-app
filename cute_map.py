"""Draw the simplified, cute map of the arena that the web chat shows: maps/map.png + maps/map.yaml.

    python3 cute_map.py ~/map/adjustedfield_clean.yaml maps/

The plan below was traced by hand from adjustedfield_clean.pgm, in its grid cells (column, row; row 0 at the
top). The yaml written next to the picture keeps the original map frame, so Kuro's live pose and the
waypoints land in the right place. Re-trace PLAN if the arena is remapped.
"""
import re
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

SCALE, AA = 8, 3  # pixels per 5 cm cell; drawn 3x larger and shrunk for smooth edges
VIEW = (200, 218, 346, 337)  # cells shown: left, top, right, bottom
NAVY, WOOD, HALL = (29, 43, 79), (247, 222, 200), (255, 246, 218)

PLAN = {
    'outline': [(209, 253), (244, 253), (244, 243), (284, 226), (331, 226), (331, 331), (243, 331), (243, 287), (209, 287)],
    'rooms': [  # tint, polygon
        ((236, 230, 255), [(209, 253), (244, 253), (244, 287), (209, 287)]),   # porch (Follow_exit)
        ((220, 245, 238), [(305, 226), (331, 226), (331, 267), (305, 267)]),   # kitchen
        ((226, 238, 255), [(243, 281), (294, 281), (294, 331), (243, 331)]),   # living room
        ((255, 227, 234), [(294, 267), (331, 267), (331, 331), (294, 331)]),   # bedroom
    ],
    'walls': [[(243, 281), (271, 281)], [(294, 287), (294, 331)], [(305, 267), (331, 267)]],
    'furniture': [(246, 244, 261, 263), (291, 241, 305, 270), (267, 316, 283, 322)],  # cupboard, counter, table
    'doors': [(331, 273, 331, 288)],  # the opening on the east side
}


def load(yaml_path):
    text = Path(yaml_path).read_text()
    res = float(re.search(r'^resolution:\s*([-\d.e]+)', text, re.M)[1])
    nums = re.findall(r'-?\d+\.?\d*(?:e-?\d+)?', text[text.index('origin:'):].split('negate')[0])
    image = re.search(r'^image:\s*(\S+)', text, re.M)[1].strip('\'"')
    height = Image.open(Path(yaml_path).with_name(image)).height
    return res, float(nums[0]), float(nums[1]), height


def build(yaml_path, out_dir):
    res, ox, oy, height = load(yaml_path)
    k = SCALE * AA
    px = lambda pts: [((c - VIEW[0]) * k, (r - VIEW[1]) * k) for c, r in pts]
    size = ((VIEW[2] - VIEW[0]) * k, (VIEW[3] - VIEW[1]) * k)

    shadow = Image.new('L', size, 0)
    ImageDraw.Draw(shadow).polygon(px(PLAN['outline']), fill=70)
    shadow = shadow.filter(ImageFilter.GaussianBlur(k * 1.2))
    img = Image.new('RGBA', size, (*NAVY, 0))
    img.putalpha(shadow.transform(size, Image.AFFINE, (1, 0, -k * 0.5, 0, 1, -k * 1.2)))
    d = ImageDraw.Draw(img)

    d.polygon(px(PLAN['outline']), fill=HALL)
    for tint, poly in PLAN['rooms']:
        d.polygon(px(poly), fill=tint)
    for c0, r0, c1, r1 in PLAN['furniture']:
        (x0, y0), (x1, y1) = px([(c0, r0), (c1, r1)])
        d.rounded_rectangle((x0, y0, x1, y1), radius=k * 1.6, fill=WOOD, outline=NAVY, width=int(k * 0.55))
    for wall in PLAN['walls']:
        d.line(px(wall), fill=NAVY, width=int(k * 0.9), joint='curve')
        for x, y in px(wall):  # round ends
            d.ellipse((x - k * 0.45, y - k * 0.45, x + k * 0.45, y + k * 0.45), fill=NAVY)
    outline = px(PLAN['outline'])
    d.line(outline + outline[:2], fill=NAVY, width=int(k * 1.3), joint='curve')
    for c0, r0, c1, r1 in PLAN['doors']:  # a gap in the wall, floor showing through
        (x0, y0), (x1, y1) = px([(c0, r0), (c1, r1)])
        d.rectangle((x0 - k * 0.7, y0, x1 + k * 0.7, y1), fill=(255, 227, 234))

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    img.resize((size[0] // AA, size[1] // AA), Image.LANCZOS).save(out / 'map.png', optimize=True)
    # the picture's bottom-left corner is cell (VIEW[0], VIEW[3]); y grows upward in the map frame
    (out / 'map.yaml').write_text(f'image: map.png\nresolution: {res / SCALE}\n'
                                  f'origin: [{ox + VIEW[0] * res:.4f}, {oy + (height - VIEW[3]) * res:.4f}, 0]\n'
                                  f'# drawn by cute_map.py from {Path(yaml_path).name}\n')
    return out / 'map.png'


if __name__ == '__main__':
    print(build(sys.argv[1], sys.argv[2]))
