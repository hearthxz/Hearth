"""Draws the Hearth icon (same geometry as icon.svg) -> icon.png + icon.ico. Needs Pillow."""
from PIL import Image, ImageDraw
S = 4  # supersample
N = 512 * S

def bez(p0, p1, p2, p3, n=24):
    out = []
    for i in range(n + 1):
        t = i / n; u = 1 - t
        out.append((u**3*p0[0]+3*u*u*t*p1[0]+3*u*t*t*p2[0]+t**3*p3[0],
                    u**3*p0[1]+3*u*u*t*p1[1]+3*u*t*t*p2[1]+t**3*p3[1]))
    return out

def path(start, segs):
    pts, cur = [], start
    for c1, c2, end in segs:
        pts += bez(cur, c1, c2, end); cur = end
    return pts

def sc(pts): return [(x*S, y*S) for x, y in pts]

img = Image.new("RGBA", (N, N), (0, 0, 0, 0))
# background: vertical gradient clipped to rounded square
bg = Image.new("RGBA", (N, N))
d = ImageDraw.Draw(bg)
for y in range(N):
    t = y / N
    d.line([(0, y), (N, y)], fill=(int(34-18*t), int(38-20*t), int(46-24*t), 255))
mask = Image.new("L", (N, N), 0)
ImageDraw.Draw(mask).rounded_rectangle([0, 0, N-1, N-1], radius=112*S, fill=255)
img.paste(bg, (0, 0), mask)
d = ImageDraw.Draw(img)

# warm ember glow under the cube
glow = Image.new("RGBA", (N, N), (0, 0, 0, 0))
g = ImageDraw.Draw(glow)
for r in range(200, 0, -4):
    a = int(70 * (1 - r/200) ** 2)
    g.ellipse([256*S-r*S*1.2, 400*S-r*S*0.4, 256*S+r*S*1.2, 400*S+r*S*0.4], fill=(255, 140, 40, a))
img = Image.alpha_composite(img, glow)
d = ImageDraw.Draw(img)

top   = [(256,170),(366,233),(256,296),(146,233)]
left  = [(146,233),(256,296),(256,420),(146,357)]
right = [(256,296),(366,233),(366,357),(256,420)]
d.polygon(sc(left),  fill=(47,179,106,255))
d.polygon(sc(right), fill=(29,127,76,255))
d.polygon(sc(top),   fill=(110,231,160,255))
for poly in (top, left, right):
    d.line(sc(poly + [poly[0]]), fill=(14,60,36,255), width=3*S, joint="curve")

flame = path((256,92), [((292,134),(322,164),(300,214)), ((291,234),(274,244),(256,244)),
                         ((236,244),(219,234),(212,214)), ((202,186),(232,166),(240,140)),
                         ((244,126),(250,112),(256,92))])
d.polygon(sc(flame), fill=(255,122,36,255))
inner = path((256,150), [((276,178),(290,196),(280,222)), ((275,234),(266,240),(256,240)),
                          ((244,240),(234,232),(232,218)), ((228,200),(246,184),(256,150))])
d.polygon(sc(inner), fill=(255,214,92,255))

img = img.resize((512, 512), Image.LANCZOS)
img.save("assets/icon.png")
img.save("assets/icon.ico", sizes=[(16,16),(24,24),(32,32),(48,48),(64,64),(128,128),(256,256)])
print("icon written")
