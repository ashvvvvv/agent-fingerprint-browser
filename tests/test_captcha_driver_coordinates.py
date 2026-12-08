"""Grid coordinates must work for both click answers and drag waypoints."""
import importlib.util
from pathlib import Path


def test_grid_answer_resolves_click_drag_and_submit_without_mutation():
    path = Path(__file__).resolve().parents[1] / "tools" / "captcha-driver" / "solve_loop.py"
    spec = importlib.util.spec_from_file_location("captcha_solve_loop", path)
    driver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(driver)
    grid = {"origin": [40, 60], "step": 25, "cols": 10, "rows": 8}
    click = {"type": "click", "col": 2, "row": 3}
    drag = {"type": "drag", "from": {"col": 1, "row": 2},
            "to": {"col": 4, "row": 5}, "waypoints": [{"col": 2, "row": 4}]}
    submit = {"type": "click", "x": 240, "y": 260, "coord_space": "image_px"}
    result = driver.resolve_actions([click, drag, submit], grid)
    assert result[0] == {"type": "click", "x": 90, "y": 135, "coord_space": "image_px"}
    assert result[1]["from"]["x"] == 65
    assert result[1]["to"]["y"] == 185
    assert result[1]["waypoints"][0] == {"x": 90, "y": 160, "coord_space": "image_px"}
    assert result[2] == submit
    assert click["col"] == 2 and drag["from"]["col"] == 1
