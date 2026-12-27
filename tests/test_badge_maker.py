import importlib.util
import sys
from pathlib import Path

import pytest

from cubiko_mcp.gcode import read_program
from cubiko_mcp.jobs import JobStore

_spec = importlib.util.spec_from_file_location("badge_maker", Path(__file__).parents[1] / "tools" / "badge_maker.py")
maker = importlib.util.module_from_spec(_spec)
sys.modules["badge_maker"] = maker
_spec.loader.exec_module(maker)

SAMPLE = ["badge", "--above", "ROBOTICS CLUB", "--above", "SPRINGFIELD VALLEY TOWN CENTER", "--beside", "2025", "2026",
          "--name", "ALEX Q. SAMPLE", "--below", "PAST MENTOR"]  # fmt: skip


def test_the_server_accepts_every_job(tmp_path):
    maker.main([*SAMPLE, "--out", str(tmp_path / "badge")])
    maker.main(["depth-test", "--out", str(tmp_path / "depth-test")])
    store = JobStore(tmp_path / "saved")
    depths = {}
    for file in sorted(tmp_path.glob("*.nc")):
        saved = store.save(file.name, file.read_text())
        assert saved["reasons_it_cannot_cut"] == []
        depths[file.name] = saved["extent_mm"]["Z"][0]
    assert depths == {"badge.nc": -0.2, "badge-cutout.nc": -1.65, "depth-test.nc": -0.4}


def test_the_lettering_stays_on_the_front(tmp_path):
    maker.main([*SAMPLE, "--out", str(tmp_path / "badge")])
    shape = maker.Shape()
    points = [maker.from_bed(p, shape) for path in maker.cuts(read_program((tmp_path / "badge.nc").read_text())) for p in path]
    assert min(u for u, _ in points) >= maker.MARGIN and max(u for u, _ in points) <= shape.width - maker.MARGIN
    assert min(v for _, v in points) >= maker.BOTTOM_ROOM and max(v for _, v in points) <= shape.face - maker.FOLD_ROOM


def test_the_badge_is_turned_and_not_mirrored():
    shape = maker.Shape()
    (ox, oy), (rx, ry), (ux, uy) = (maker.to_bed(p, shape) for p in ((0, 0), (1, 0), (0, 1)))
    assert (rx - ox) * (uy - oy) - (ry - oy) * (ux - ox) == pytest.approx(1)
    assert maker.from_bed(maker.to_bed((3, 7), shape), shape) == pytest.approx((3, 7))


def test_the_outline_leaves_the_badge_at_full_size():
    xs, ys = zip(*(p for path in maker.cuts(read_program(maker.cutout_job(maker.Shape(), 1.6))) for p in path), strict=True)
    assert max(xs) - min(xs) - maker.OUTLINE_BIT == pytest.approx(107.95, abs=0.02)
    assert max(ys) - min(ys) - maker.OUTLINE_BIT == pytest.approx(76.2, abs=0.02)


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--below", "A LINE THAT IS MUCH TOO LONG TO FIT ON ANY POCKET BADGE"], "too long"),
        (["--below", "50 €"], "no letter"),
        (["--below", ""], "empty"),
        (["--emblem", "30"], "smaller emblem"),
        (["--depth", "1"], "depth"),
        (["--length", "150"], "outside the allowed range"),
    ],
)
def test_what_cannot_be_made_is_refused(tmp_path, extra, message):
    with pytest.raises(SystemExit, match=message):
        maker.main([*SAMPLE, *extra, "--out", str(tmp_path / "badge")])


def test_accents_are_drawn():
    assert len(maker.letter("É", 4, 0.5, 60)[1]) == len(maker.letter("E", 4, 0.5, 60)[1]) + 1


def test_deep_strokes_take_several_passes():
    moves = [m for m in read_program(maker.depth_test_job()).moves if m.feed is not None]
    drops = [a.z - b.z for a, b in zip(moves, moves[1:]) if (a.x, a.y) == (b.x, b.y) and 0 > a.z > b.z]
    assert drops and max(drops) <= maker.DEEPEST_PASS + 1e-6
    entries = [b.z for b in moves if b.z < 0]
    assert min(entries) == -0.4


TRIAL = ["trial", *SAMPLE[1:]]


def test_a_trial_stays_on_its_piece_and_clear_of_the_depth_test(tmp_path):
    maker.main([*TRIAL, "--width", "76", "--height", "45", "--out", str(tmp_path / "trial")])
    store = JobStore(tmp_path / "saved")
    tested = store.save("test.nc", (tmp_path / "trial-test.nc").read_text())["extent_mm"]
    lettered = store.save("three.nc", (tmp_path / "trial-3.nc").read_text())["extent_mm"]
    for extent in (tested, lettered):
        assert 34.5 + 4 <= extent["X"][0] and extent["X"][1] <= 110.5 - 4
        assert 32.5 + 4 <= extent["Y"][0] and extent["Y"][1] <= 77.5 - 4
    assert tested["Y"][1] + 1.5 < lettered["Y"][0]
    assert tested["Z"][0] == -0.4 and lettered["Z"][0] == -0.2


def test_a_v_bit_cuts_wider_when_it_goes_deeper():
    bit = maker.Bit(0.1, 90)
    assert (bit.width(0.1), bit.width(0.2)) == pytest.approx((0.3, 0.5))
    assert maker.FLAT.width(0.1) == maker.FLAT.width(0.4) == 0.5


def test_a_piece_that_is_too_small_is_refused(tmp_path):
    with pytest.raises(SystemExit, match="at any depth"):
        maker.main([*TRIAL, "--height", "20", "--out", str(tmp_path / "trial")])
