# Example jobs

For wood and an engraving bit, at 10000 rpm. X and Y count from the machine's work zero, which is the front left corner of travel unless you set another. Check that your material and clamps fit the area. Z0 is the top of the material.

| Job | Area | Depth | Tried on a real Cubiko? |
| --- | --- | --- | --- |
| [`first-cut.nc`](first-cut.nc), a 20 mm square | X 60 to 80, Y 45 to 65 | 0.3 mm | Yes. It came out about 2 mm deep, and the cause was not proven |
| [`manger.nc`](manger.nc), a manger scene with "2026" | X 41 to 99, Y 17 to 88 | 0.5 mm | Yes. Thin, shallow lines, as planned, and the bit did not slip |
| [`ornament.nc`](ornament.nc), a Christmas ornament with "2026" | X 45 to 95, Y 15 to 85.5 | 0.5 mm | **No.** It has only passed the server's job check |

Do an air run first, and set the height by touching the material. The [setup guide](../docs/setup-guide.md#part-5-cut-a-job) has the steps.

| `manger.nc` | `ornament.nc` |
| --- | --- |
| ![Manger scene](manger-preview.png) | ![Ornament](ornament-preview.png) |

## Pocket badges

[`tools/badge_maker.py`](../tools/badge_maker.py) turns lines of text into a badge for two-color engraving plastic: a thin color layer over white, with the letters cut through it. The badge is folded by hand after the engraving. Run it from the repository:

```
python tools/badge_maker.py badge --above "ROBOTICS CLUB" --above "SPRINGFIELD" --beside 2025 2026 \
    --name "ALEX SAMPLE" --below "MENTOR" --out out/badge
python tools/badge_maker.py depth-test --out out/depth-test
```

| Job | Bit | What it does |
| --- | --- | --- |
| `depth-test.nc` | 0.5 mm flat end mill | The same word at six depths, on scrap. Pick the first depth that shows clean white, add a little, and pass it as `--depth` |
| `badge.nc` | 0.5 mm flat end mill | The lettering |
| `badge-cutout.nc` | 1/16" flat end mill | The outline, 0.05 mm deeper than the plastic. Put a board you can cut into under it |

To practice on a flat piece of scrap with a V bit, use `trial` with the size of the piece and the bit's angle. It puts a depth test along the front edge, and writes the lettering once for each depth in the test, so you can pick one after looking at it:

```
python tools/badge_maker.py trial --width 76 --height 45 --angle 90 --above "ROBOTICS CLUB" \
    --name "ALEX SAMPLE" --below "MENTOR" --out out/trial
```

**No badge has been cut yet.** The jobs have only passed the server's job check. The depth (0.2 mm), feeds and speed are starting values to test. Rowmark gives an [engraving depth of 0.005" (0.13 mm)](https://www.rowmark.com/products/ultragrave) for its UltraGrave plastic, which can be bent with heat.

- The sheet has to lie flat, because the server doesn't follow an uneven surface.
- A flat end mill keeps the strokes equally wide if the depth varies a little. A V bit doesn't: at 90 degrees, 0.1 mm deeper is 0.2 mm wider.
- Set the height again after changing the bit.

![Badge preview](badge-preview.png)
