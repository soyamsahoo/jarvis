"""actions/projector.py — content on the projection stage.

The stage itself is Qt, so these tests cover the Qt-free half: what the tool
does with whatever shape the model sends, and that a UI which cannot project
still gets the document onto the board instead of losing it.
"""
from __future__ import annotations

import os
import tempfile
import unittest

from actions import projector as action


class ShapeTests(unittest.TestCase):
    def test_defaults_are_safe(self) -> None:
        title, text, image = action.shape({})
        self.assertEqual(title, "PROJECTION")
        self.assertEqual(text, "")
        self.assertEqual(image, "")

    def test_a_missing_parameters_object_does_not_raise(self) -> None:
        self.assertEqual(action.shape(None)[0], "PROJECTION")
        self.assertEqual(action.shape(["not", "a", "dict"])[0], "PROJECTION")

    def test_content_is_an_alias_for_text(self) -> None:
        self.assertEqual(action.shape({"content": "body"})[1], "body")

    def test_path_is_an_alias_for_image(self) -> None:
        self.assertEqual(action.shape({"path": r"D:\a.png"})[2], r"D:\a.png")

    def test_long_text_is_bounded(self) -> None:
        _, text, _ = action.shape({"text": "x" * (action.MAX_TEXT + 500)})
        self.assertEqual(len(text), action.MAX_TEXT)

    def test_title_is_bounded(self) -> None:
        self.assertLessEqual(len(action.shape({"title": "t" * 500})[0]),
                             action.MAX_TITLE)

    def test_crlf_becomes_lf_because_the_plate_is_not_a_console(self) -> None:
        self.assertEqual(action.shape({"text": "a\r\nb"})[1], "a\nb")


class DescribeTests(unittest.TestCase):
    def test_a_picture_is_described_as_the_picture(self) -> None:
        self.assertIn("on the projector", action.describe("SCAN", "", r"D:\a.png"))

    def test_a_picture_with_a_note_says_so(self) -> None:
        self.assertIn("underneath", action.describe("SCAN", "note", r"D:\a.png"))

    def test_a_long_document_reports_its_size(self) -> None:
        text = action.describe("REPORT", " ".join(["word"] * 50), "")
        self.assertIn("50 words", text)

    def test_a_short_note_does_not_count_words(self) -> None:
        self.assertNotIn("words", action.describe("NOTE", "two words", ""))


class _Stage:
    """A player with the stage, recording exactly what it was handed."""

    def __init__(self) -> None:
        self.projected: list[tuple[str, str, str]] = []
        self.boarded: list[tuple[str, str]] = []

    def show_projector(self, title: str, text: str, image: str = "") -> None:
        self.projected.append((title, text, image))

    def show_content(self, title: str, text: str) -> None:
        self.boarded.append((title, text))


class ProjectorActionTests(unittest.TestCase):
    def test_tool_metadata(self) -> None:
        self.assertEqual(action.TOOL["name"], "show_projector")
        self.assertIs(action.TOOL["handler"], action.show_projector)
        self.assertEqual(action.TOOL["parameters"]["required"], [])
        self.assertEqual(action.TOOL["parameters"]["type"], "OBJECT")

    def test_text_reaches_the_stage(self) -> None:
        player = _Stage()
        said = action.show_projector({"title": "Report", "text": "Body"}, player)
        self.assertEqual(player.projected, [("Report", "Body", "")])
        self.assertIn("on the projector", said)
        self.assertEqual(player.boarded, [])

    def test_a_real_picture_reaches_the_stage(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "shot.png")
            with open(path, "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\n")
            player = _Stage()
            action.show_projector({"title": "Shot", "image": path}, player)
        self.assertEqual(player.projected, [("Shot", "", path)])

    def test_a_missing_picture_falls_back_to_the_text(self) -> None:
        player = _Stage()
        said = action.show_projector(
            {"title": "Report", "text": "Body", "image": r"D:\nope\missing.png"},
            player,
        )
        self.assertEqual(player.projected, [("Report", "Body", "")])
        self.assertIn("could not find that picture", said)

    def test_a_missing_picture_and_no_text_projects_nothing(self) -> None:
        player = _Stage()
        said = action.show_projector({"image": r"D:\nope\missing.png"}, player)
        self.assertEqual(player.projected, [])
        self.assertIn("projector is empty", said)

    def test_an_empty_request_says_what_is_needed(self) -> None:
        player = _Stage()
        said = action.show_projector({}, player)
        self.assertEqual(player.projected, [])
        self.assertIn("nothing to project", said)

    def test_a_ui_without_the_stage_uses_the_board(self) -> None:
        class BoardOnly:
            def __init__(self) -> None:
                self.boarded: list[tuple[str, str]] = []

            def show_content(self, title: str, text: str) -> None:
                self.boarded.append((title, text))

        player = BoardOnly()
        said = action.show_projector({"title": "Report", "text": "Body"}, player)
        self.assertEqual(player.boarded, [("Report", "Body")])
        self.assertIn("on the board", said)

    def test_a_stage_that_raises_falls_back_and_still_answers(self) -> None:
        class Broken(_Stage):
            def show_projector(self, title: str, text: str, image: str = "") -> None:
                raise RuntimeError("no window")

        player = Broken()
        said = action.show_projector({"title": "Report", "text": "Body"}, player)
        self.assertEqual(player.boarded, [("Report", "Body")])
        self.assertIn("on the board", said)

    def test_no_player_at_all_is_a_sentence_not_a_crash(self) -> None:
        said = action.show_projector({"title": "Report", "text": "Body"}, None)
        self.assertIn("not attached", said)

    def test_wrong_parameter_types_never_raise(self) -> None:
        for params in ({}, {"text": 12}, {"image": object()}, {"title": None}):
            self.assertIsInstance(action.show_projector(params, _Stage()), str)


if __name__ == "__main__":
    unittest.main()
