from cubiko_mcp import grbl


def test_status_with_four_axes_and_offset():
    report = grbl.parse_status("<Hold:1|MPos:1.000,2.000,-3.000,0.000|FS:500,8000|WCO:0.500,0.000,-1.000,0.000|Pn:PZ>")
    grbl.fill_positions(report, report["work_offset"])
    assert (report["state"], report["substate"]) == ("Hold", "1")
    assert report["work_position"] == {"X": 0.5, "Y": 2.0, "Z": -2.0, "A": 0.0}
    assert (report["feed_rate"], report["spindle_speed"]) == (500, 8000)
    assert report["active_input_pins"] == "PZ"


def test_machine_position_from_work_position():
    report = grbl.parse_status("<Idle|WPos:1.000,1.000,1.000|F:0>")
    grbl.fill_positions(report, {"X": 2.0, "Y": 0.0, "Z": -1.0})
    assert report["machine_position"] == {"X": 3.0, "Y": 1.0, "Z": 0.0}


def test_other_lines_are_not_status():
    assert grbl.parse_status("ok") is None
    assert grbl.parse_status("[MSG:Check Door]") is None


def test_unknown_settings_are_kept():
    settings = grbl.parse_settings(["$100=800.000", "$40=1", "$2_1=0 (x)", "noise"])
    assert [(s["setting"], s["value"]) for s in settings] == [("$100", "800.000"), ("$40", "1"), ("$2_1", "0")]
    assert settings[0]["name"] == "X-axis steps per mm"
    assert settings[1]["name"] is None


def test_codes():
    assert grbl.parse_code("ALARM:1")[:2] == ("alarm", 1)
    assert grbl.parse_code("error:99")[:2] == ("error", 99)
    assert grbl.parse_code("ok") is None
