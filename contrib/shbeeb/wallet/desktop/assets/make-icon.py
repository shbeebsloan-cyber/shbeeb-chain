# Draws the Shbeeb Wallet icon (gold tile, dark "S" coin mark): python3 make-icon.py -> icon-1024.png, icon.ico
from PIL import Image, ImageDraw, ImageFont, ImageFilter
S = 1024
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
shadow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
ImageDraw.Draw(shadow).rounded_rectangle((100, 112, 924, 936), 185, fill=(0, 0, 0, 110))
img.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(18)))
tile = Image.new("RGBA", (S, S), (0, 0, 0, 0))
grad = Image.new("RGBA", (S, S))
for y in range(S):                                   # gold gradient, light at the top
    t = y / S
    grad.paste((int(255 - 30 * t), int(214 - 70 * t), int(122 - 90 * t), 255), (0, y, S, y + 1))
mask = Image.new("L", (S, S), 0)
ImageDraw.Draw(mask).rounded_rectangle((100, 100, 924, 924), 185, fill=255)
tile.paste(grad, (0, 0), mask)
img.alpha_composite(tile)
d = ImageDraw.Draw(img)
d.ellipse((262, 262, 762, 762), outline=(26, 19, 5, 255), width=34)          # coin rim
font = None
for f in ("/System/Library/Fonts/SFNS.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/Library/Fonts/Arial Bold.ttf"):
    try:
        font = ImageFont.truetype(f, 360); break
    except OSError:
        pass
d.text((512, 520), "S", font=font, fill=(26, 19, 5, 255), anchor="mm")
img.save("icon-1024.png")
img.save("icon.ico", sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)])
