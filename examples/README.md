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
