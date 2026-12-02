"""Unit tests for the deterministic logic of the Python indexer.

These tests cover the pure helpers that must match the JavaScript implementation
exactly (geocoding, EXIF date formatting, rounding, coordinate parsing, OWL-ViT
label enrichment, archive assembly). They do NOT run the ML models, so they are
fast and require no model downloads.

Run with:  pytest        (from the python/ directory)
"""
import datetime as dt
import importlib.util
import json
import logging
import math
import os
import re
from pathlib import Path

import pytest

# Load the built, self-contained program if present (it has the cities/labels/
# FINAL_HTML data embedded); otherwise fall back to the source module (logic
# only, empty data blobs -- the data-dependent tests then skip). Build the data
# with: `cd web && mvn clean verify` then `cd python && python tools/build_embedded.py`.
_HERE = Path(__file__).resolve().parent
_DIST = _HERE.parent / "dist" / "indexer.py"
_SRC = _HERE.parent / "src" / "ml_media_archive" / "indexer.py"
_MODULE_PATH = _DIST if _DIST.is_file() else _SRC

_spec = importlib.util.spec_from_file_location("ml_media_archive_indexer", _MODULE_PATH)
idx = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(idx)

_HAVE_DATA = bool(idx.CITIES_GZ_B64)
needs_data = pytest.mark.skipif(
    not _HAVE_DATA,
    reason="data not embedded; build dist with mvn verify + tools/build_embedded.py")


# --- rounding helpers ------------------------------------------------------
def test_to_fixed_number_matches_js_tofixed():
    # Same results as JavaScript Number(v.toFixed(4)): both use IEEE-754
    # doubles, so e.g. 0.99615 is stored as 0.996149... and rounds down.
    assert idx.to_fixed_number(0.58523, 4) == 0.5852
    assert idx.to_fixed_number(0.025, 4) == 0.025
    assert idx.to_fixed_number(0.99615, 4) == 0.9961
    assert idx.to_fixed_number(0.99625, 4) == 0.9962


def test_change_double_precision_drops_trailing_zeros():
    assert idx.change_double_precision(1.0620001, 3) == 1.062
    assert idx.change_double_precision(3.39, 3) == 3.39


def test_format_bytes():
    assert idx.format_bytes(0) == "0 Bytes"
    assert idx.format_bytes(1213670) == "1.16 MB"


# --- status panel helpers (mirror the web UI status block) ------------------
def test_compress_statuses_matches_js():
    assert idx.compress_statuses([]) == ""
    assert idx.compress_statuses(["Success"]) == "Success(1)"
    assert (idx.compress_statuses(["Success", "Success", "Video error: x", "Success"])
            == "Success(2), Error(1), Success(1)")


def test_format_time_interval():
    assert idx._format_time_interval(0) == "00:00:00.000"
    assert idx._format_time_interval(65000) == "00:01:05.000"
    assert idx._format_time_interval(90061500) == "1d 01:01:01.500"


def test_status_reporter_accumulates_and_is_silent_when_disabled():
    import io
    buf = io.StringIO()
    r = idx.StatusReporter(stream=buf, enabled=False)
    r.start(2)
    r.set_backend("cpu")
    r.file_done("Success")
    r.file_done("Video error: y")
    r.finish()
    assert r.values["files_indexed"] == "2"
    assert r.values["files_success"] == "1"
    assert r.values["files_error"] == "1"
    assert r.values["progress"] == "100.00%"
    assert r.values["last10"] == "Success(1), Error(1)"
    # disabled reporter must not draw the panel
    assert "Indexing status" not in buf.getvalue()


def test_status_reporter_renders_panel_on_tty():
    import io
    import re
    buf = io.StringIO()
    r = idx.StatusReporter(stream=buf, enabled=True)
    r.start(1)
    r.set_backend("cuda")
    r.file_done("Success")
    plain = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", buf.getvalue())
    assert "--- Indexing status ---" in plain
    assert "Total Files to Index:" in plain
    assert "Processing ML Backend:" in plain
    # web-only rows must NOT appear
    assert "Screen Wake Lock" not in plain
    assert "Current Image" not in plain


# --- device resolution -----------------------------------------------------
def _force_no_cuda(monkeypatch):
    """Make `import torch` raise, so cuda is treated as unavailable."""
    import builtins
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "torch":
            raise ImportError("simulated: torch unavailable")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)


def test_resolve_device_cpu_is_always_cpu():
    assert idx.resolve_device("cpu") == "cpu"


def test_resolve_device_auto_returns_known_backend():
    assert idx.resolve_device("auto") in ("cpu", "cuda")


def test_resolve_device_cuda_falls_back_to_cpu_without_gpu(monkeypatch):
    """Requesting 'cuda' with no GPU must fall back to CPU (not crash)."""
    _force_no_cuda(monkeypatch)
    assert idx.resolve_device("cuda") == "cpu"


def test_resolve_device_auto_falls_back_to_cpu_without_torch(monkeypatch):
    """When a GPU/torch is unavailable, 'auto' must fall back to CPU."""
    _force_no_cuda(monkeypatch)
    assert idx.resolve_device("auto") == "cpu"


# --- date formatting -------------------------------------------------------
def test_parse_and_format_exif_date():
    parsed = idx._parse_exif_image_date("2025:04:27 20:41:02")
    assert idx.js_date_iso(parsed) == "2025-04-27T20:41:02.000Z"


def test_js_date_iso_has_millisecond_z_suffix():
    value = dt.datetime(2025, 4, 9, 6, 27, 35, tzinfo=dt.timezone.utc)
    assert idx.js_date_iso(value) == "2025-04-09T06:27:35.000Z"


# --- coordinate parsing (video metadata) -----------------------------------
def test_extract_coordinates_signed():
    assert idx.extract_coordinates("+52.1486+004.3914/") == (52.1486, 4.3914)


def test_extract_coordinates_with_hemisphere_letters():
    lat, lon = idx.extract_coordinates("20.8822N 86.8869W 4.300m")
    assert lat == pytest.approx(20.8822)
    assert lon == pytest.approx(-86.8869)


def test_extract_coordinates_empty():
    assert idx.extract_coordinates("") == (None, None)
    assert idx.extract_coordinates(None) == (None, None)


# --- haversine -------------------------------------------------------------
def test_haversine_zero_distance():
    assert idx.haversine(52.0, 4.0, 52.0, 4.0) == pytest.approx(0.0, abs=1e-9)


# --- closest cities (needs the embedded / dev cities DB) -------------------
@needs_data
def test_closest_cities_image_location_matches_reference():
    cities = idx.find_closest_cities(35.4177989, 24.651368299999998, 3, 5)
    names = [(c["name"], c["distance"]) for c in cities]
    assert names == [("Panormos", 3.583), ("Perama", 7.084), ("Rethymno", 16.388)]


@needs_data
def test_closest_cities_video_location_matches_reference():
    cities = idx.find_closest_cities(52.0799, 4.3854, 3, 5)
    names = [c["name"] for c in cities]
    assert names[:2] == ["Essesteijn", "Voorburg"]
    assert cities[0]["distance"] == 1.062
    assert cities[0]["country_code"] == "NL"


# --- detection conversion --------------------------------------------------
def test_convert_detections_normalises_and_rounds():
    raw = [{"label": "car", "score": 0.585234,
            "box": {"xmin": 93.1, "ymin": 18.0, "xmax": 1278.0, "ymax": 181.0}}]
    out = idx.convert_detections(raw, idx.MODEL_DETR, 1280, 720)
    assert out[0]["label"] == "car"
    assert out[0]["probability"] == 0.5852
    assert out[0]["modelName"] == idx.MODEL_DETR
    box = out[0]["box"]
    assert box["xmin"] == round(93.1 / 1280, 4)
    assert box["ymax"] == round(181.0 / 720, 4)
    assert list(box.keys()) == ["ymin", "xmin", "ymax", "xmax"]


# --- OWL-ViT probability <-> threshold mapping -----------------------------
def test_owlvit_threshold_mapping_is_monotonic():
    reg = idx.ModelRegistry([idx.MODEL_OWLVIT], device="cpu")
    t = reg._map_probability_to_threshold(0.55)
    assert 0 < t < 1
    assert reg._map_probability_to_threshold(0.9) > reg._map_probability_to_threshold(0.1)


@needs_data
def test_owlvit_label_enrichment():
    reg = idx.ModelRegistry([idx.MODEL_OWLVIT], device="cpu")
    reg._enrich_owlvit_labels()
    assert reg._owlvit_candidates, "candidate prompts should not be empty"
    sample = reg._owlvit_candidates[0]
    assert reg._owlvit_reverse[sample][0].isupper()


def test_deduplicate_boxes_keeps_higher_score():
    reg = idx.ModelRegistry([idx.MODEL_OWLVIT], device="cpu")
    a = {"label": "pen", "score": 0.6, "box": {"xmin": 10, "ymin": 10, "xmax": 50, "ymax": 50}}
    b = {"label": "pen", "score": 0.9, "box": {"xmin": 12, "ymin": 11, "xmax": 51, "ymax": 52}}
    kept = reg._deduplicate_boxes([a, b], 20)
    assert len(kept) == 1
    assert kept[0]["score"] == 0.9


# --- archive assembly ------------------------------------------------------
@needs_data
def test_build_archive_html_embeds_sourcedata():
    sample = [{
        "fileName": "x.jpg", "filePath": "d/x.jpg",
        "lastModifiedDate": dt.datetime(2025, 1, 1, tzinfo=dt.timezone.utc),
        "objectsDetected": [], "desc": "", "previewData": None,
        "dateCreated": dt.datetime(2025, 1, 1, tzinfo=dt.timezone.utc),
        "exifData": {}, "ocrText": "", "isImage": True, "isVideo": False,
        "framesData": [], "fileType": "image/jpeg", "width": 1, "height": 1,
        "videoDuration": 0, "fileSize": 1, "checkSum": "abc", "processingStatus": "Success",
    }]
    html = idx.build_archive_html(sample)
    assert "{source_data}" not in html
    assert "2025-01-01T00:00:00.000Z" in html
    # the data is in its own <script> element directly before the app <script> element,
    # whose declaration of sourceData is removed
    assert html.count('<script>let sourceData=[{"fileName":"x.jpg"') == 1
    assert html.count('"processingStatus":"Success"}];</script><script>') == 1
    assert "DUMMY_REPLACEMENT_CONST=0;" in html
    assert "sourceData={source_data}" not in html


# A FINAL_HTML like the real one: the last <script> element before {source_data} is the app script.
_FAKE_FINAL_HTML = ("<html><head><script>lib()</script></head><body>"
                    "<script>let a=1;let sourceData={source_data},DUMMY_REPLACEMENT_CONST=0;app()</script>"
                    "</body></html>")


@pytest.fixture
def fake_final_html(monkeypatch):
    monkeypatch.setattr(idx, "_final_html_cache", _FAKE_FINAL_HTML)


def _data_scripts(html):
    """[(start, array, end)] of the data <script> elements of an archive in the current format (see write_archive)."""
    return re.findall(r"<script>(let sourceData=|sourceData=sourceData\.concat\()(\[.*?\])(\)?;)</script>", html)


def test_write_archive_puts_the_data_before_the_app_script(fake_final_html):
    items = [{"fileName": "a.jpg", "n": 1},
             {"fileName": "b.jpg", "d": dt.datetime(2025, 1, 1, tzinfo=dt.timezone.utc)}]
    assert idx.build_archive_html(items) == (
        "<html><head><script>lib()</script></head><body>"
        '<script>let sourceData=[{"fileName":"a.jpg","n":1},{"fileName":"b.jpg","d":"2025-01-01T00:00:00.000Z"}];</script>'
        "<script>let a=1;let DUMMY_REPLACEMENT_CONST=0;app()</script>"
        "</body></html>")


def test_write_archive_without_items(fake_final_html):
    assert idx.build_archive_html([]) == (
        "<html><head><script>lib()</script></head><body>"
        "<script>let sourceData=[];</script>"
        "<script>let a=1;let DUMMY_REPLACEMENT_CONST=0;app()</script>"
        "</body></html>")


def test_write_archive_splits_the_data_into_several_scripts(fake_final_html, monkeypatch):
    monkeypatch.setattr(idx, "MAX_SCRIPT_LENGTH", 120)
    items = [{"fileName": f"{i}.jpg", "text": "x" * (i % 7)} for i in range(50)]
    html = idx.build_archive_html(items)
    scripts = _data_scripts(html)
    assert len(scripts) > 5
    assert scripts[0][0] == "let sourceData=" and scripts[0][2] == ";"
    assert all(start == "sourceData=sourceData.concat(" and end == ");" for start, _, end in scripts[1:])
    assert all(len(start) + len(array) + len(end) <= 120 for start, array, end in scripts)
    # each script is as full as possible: the first item of the next script does not fit into it
    for (start, array, end), (_, next_array, _) in zip(scripts, scripts[1:]):
        first_item = idx.item_to_json(json.loads(next_array)[0])
        assert len(start) + len(array) + 1 + len(first_item) + len(end) > 120
    # every item is in exactly one script, in the original order
    assert [item for _, array, _ in scripts for item in json.loads(array)] == items
    # the data scripts are directly before the app script
    assert html.startswith("<html><head><script>lib()</script></head><body><script>let sourceData=[")
    assert html.endswith("]);</script><script>let a=1;let DUMMY_REPLACEMENT_CONST=0;app()</script></body></html>")


def test_js_string_length_counts_utf16_code_units():
    assert idx.js_string_length("") == 0
    assert idx.js_string_length("abc") == 3
    assert idx.js_string_length("été") == 3
    assert idx.js_string_length("\U0001F600") == 2  # outside the BMP: a surrogate pair in JavaScript
    assert idx.js_string_length("\udce9") == 1  # a lone surrogate


def test_write_archive_measures_the_script_length_like_javascript(fake_final_html, monkeypatch):
    items = [{"t": "\U0001F600" + "a" * 30}, {"t": "é" + "b" * 30}]
    # let sourceData=[ (16) + 1st item (40 UTF-16 code units, 39 characters) + , (1) + 2nd item (39) + ]; (2) = 98
    monkeypatch.setattr(idx, "MAX_SCRIPT_LENGTH", 98)
    assert len(_data_scripts(idx.build_archive_html(items))) == 1
    monkeypatch.setattr(idx, "MAX_SCRIPT_LENGTH", 97)
    assert len(_data_scripts(idx.build_archive_html(items))) == 2


def test_write_archive_rejects_an_item_that_is_too_large(fake_final_html, monkeypatch):
    monkeypatch.setattr(idx, "MAX_SCRIPT_LENGTH", 40)
    with pytest.raises(idx.ArchiveError, match=r'^The archive cannot be created\. The data of the file "big\.jpg" '
                                               r'is too large: 59 characters \(max\. 7\)\.$'):
        idx.build_archive_html([{"fileName": "a.jpg"}, {"fileName": "big.jpg", "t": "x" * 30}])


def test_item_to_json_writes_lone_surrogates_as_escapes():
    # A file name that is not valid UTF-8 contains lone surrogates in Python (surrogateescape).
    text = idx.item_to_json({"fileName": "caf\udce9.jpg", "desc": "été \U0001F600"})
    assert text == '{"fileName":"caf\\udce9.jpg","desc":"été \U0001F600"}'
    assert json.loads(text) == {"fileName": "caf\udce9.jpg", "desc": "été \U0001F600"}
    text.encode("utf-8")  # does not raise


def test_item_to_json_writes_nan_and_infinity_as_null_like_json_stringify():
    # Pillow returns NaN for an EXIF value 0/0; NaN is not valid JSON (JSON.parse fails).
    item = {"exifData": {"aperture": float("nan"), "focalLength": float("inf"), "exposureTime": 0.01,
                         "values": [float("-inf"), 1, (2.5, float("nan"))]}}
    assert idx.item_to_json(item) == ('{"exifData":{"aperture":null,"focalLength":null,"exposureTime":0.01,'
                                      '"values":[null,1,[2.5,null]]}}')
    assert math.isnan(item["exifData"]["aperture"])  # the item itself is not changed


def test_merge_writes_nan_of_an_older_python_archive_as_null(fake_final_html, tmp_path):
    old = tmp_path / "old.html"
    old.write_text(_FAKE_FINAL_HTML.replace("{source_data}", '[{"fileName":"a.jpg","exifData":{"aperture":NaN}}]'),
                   encoding="utf-8")
    new = tmp_path / "new.html"
    idx.merge_archives([old], new)
    assert '<script>let sourceData=[{"fileName":"a.jpg","exifData":{"aperture":null}}];</script>' in \
        new.read_text(encoding="utf-8")


def test_write_archive_file(fake_final_html, tmp_path):
    out = tmp_path / "archive.html"
    size = idx.write_archive_file([{"fileName": "é.jpg"}], out)
    assert size == len(out.read_bytes())
    assert out.read_text(encoding="utf-8") == idx.build_archive_html([{"fileName": "é.jpg"}])
    assert list(tmp_path.iterdir()) == [out]  # no .part file is left


def test_write_archive_file_leaves_nothing_behind_on_error(fake_final_html, monkeypatch, tmp_path):
    monkeypatch.setattr(idx, "MAX_SCRIPT_LENGTH", 10)
    with pytest.raises(idx.ArchiveError):
        idx.write_archive_file([{"fileName": "a.jpg"}], tmp_path / "archive.html")
    assert list(tmp_path.iterdir()) == []


# --- archive merging / updating (--merge) -----------------------------------
# Items with everything that could confuse the reader of the archive data.
_TRICKY_ITEMS = [
    {"fileName": "a.jpg", "previewData": "data:image/jpeg;base64,AAAA",
     "objectsDetected": [{"label": "cup", "probability": 0.9, "box": {"ymin": 0.1, "xmin": 0.2}}]},
    {"fileName": 'quotes " and \\ backslash \\" .jpg', "previewData": "x",
     "desc": "sourceData=[ and sourceData=sourceData.concat([ in a string ] } { ]); </p>"},
    {"fileName": "été 中文 \U0001F600.jpg", "ocrText": "line1\nline2\t  \u0001", "previewData": None,
     "nested": [[1, [2, {"a": []}]], {}, "]"]},
    {"fileName": "caf\udce9.jpg", "n": -1.5e-07, "t": True, "f": False, "z": None},
]


def _old_format_archive(items):
    """An archive in the old format: all items in sourceData=[...] in the app script."""
    return _FAKE_FINAL_HTML.replace("{source_data}", "[" + ",".join(idx.item_to_json(i) for i in items) + "]")


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 7, 64, 1 << 24])
def test_read_archive_data_reads_the_old_and_the_new_format(fake_final_html, monkeypatch, tmp_path, chunk_size):
    old = tmp_path / "old.html"
    old.write_text(_old_format_archive(_TRICKY_ITEMS), encoding="utf-8")
    assert list(idx.iter_archive_items(old, chunk_size)) == _TRICKY_ITEMS

    monkeypatch.setattr(idx, "MAX_SCRIPT_LENGTH", 200)  # several data <script> elements
    new = tmp_path / "new.html"
    idx.write_archive_file(_TRICKY_ITEMS, new)
    assert len(_data_scripts(new.read_text(encoding="utf-8"))) > 1
    assert list(idx.iter_archive_items(new, chunk_size)) == _TRICKY_ITEMS

    empty = tmp_path / "empty.html"
    idx.write_archive_file([], empty)
    assert list(idx.iter_archive_items(empty, chunk_size)) == []


@pytest.mark.parametrize("chunk_size", [5, 1 << 24])
def test_read_archive_data_errors(fake_final_html, tmp_path, chunk_size):
    def read(name, text):
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        return list(idx.iter_archive_items(path, chunk_size))

    with pytest.raises(idx.ArchiveError, match=r"^none\.html: no archive data was found\.$"):
        read("none.html", "<html><body>not an archive</body></html>")
    html = idx.build_archive_html(_TRICKY_ITEMS)
    with pytest.raises(idx.ArchiveError, match=r"^cut\.html: the archive data is not complete\.$"):
        read("cut.html", html[:html.index("caf")])
    with pytest.raises(idx.ArchiveError, match=r"^bad\.html: the archive data is not valid \(Expecting"):
        read("bad.html", html.replace('"previewData":"x"', '"previewData":"x",,'))


def test_merge_archives(fake_final_html, tmp_path):
    a, b = tmp_path / "a.html", tmp_path / "b.html"
    a.write_text(_old_format_archive(_TRICKY_ITEMS[:2]), encoding="utf-8")
    idx.write_archive_file(_TRICKY_ITEMS[2:], b)
    out = tmp_path / "merged.html"
    count, size = idx.merge_archives([a, b], out)
    assert (count, size) == (4, out.stat().st_size)
    # the items of all files in the given order, in an archive with the current viewer
    assert out.read_text(encoding="utf-8") == idx.build_archive_html(_TRICKY_ITEMS)

    count, _ = idx.merge_archives([b, a, b], out, remove_preview=True)
    items = idx.read_archive_data(out)
    assert count == len(items) == 6
    assert [item["fileName"] for item in items] == [item["fileName"] for item in _TRICKY_ITEMS[2:] + _TRICKY_ITEMS[:2] + _TRICKY_ITEMS[2:]]
    # like the web app: previewData is set to "" in every item
    assert all(item["previewData"] == "" for item in items)


def test_merge_archives_updates_one_archive_in_place(fake_final_html, tmp_path):
    archive = tmp_path / "archive.html"
    archive.write_text(_old_format_archive(_TRICKY_ITEMS), encoding="utf-8")
    assert idx.merge_archives([archive], archive)[0] == len(_TRICKY_ITEMS)
    assert archive.read_text(encoding="utf-8") == idx.build_archive_html(_TRICKY_ITEMS)
    assert list(tmp_path.iterdir()) == [archive]


def test_merge_archives_stops_at_a_file_that_cannot_be_read(fake_final_html, tmp_path):
    good, bad = tmp_path / "good.html", tmp_path / "bad.html"
    idx.write_archive_file(_TRICKY_ITEMS, good)
    bad.write_text("<html>no data</html>", encoding="utf-8")
    with pytest.raises(idx.ArchiveError, match="bad.html: no archive data was found"):
        idx.merge_archives([good, bad], tmp_path / "merged.html")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["bad.html", "good.html"]  # nothing written


def test_main_merge_with_one_file_updates_it_to_the_current_viewer(fake_final_html, tmp_path):
    # The usual way to get the latest viewer in an old archive without indexing again.
    old = tmp_path / "old.html"
    old_html = _old_format_archive(_TRICKY_ITEMS).replace("app()", "old_app()")  # an older viewer
    old.write_text(old_html, encoding="utf-8")
    new = tmp_path / "new.html"
    assert idx.main(["--merge", str(old), "-o", str(new)]) == 0
    assert new.read_text(encoding="utf-8") == idx.build_archive_html(_TRICKY_ITEMS)  # current viewer, same data
    assert old.read_text(encoding="utf-8") == old_html  # the old archive is not changed


def test_main_merge(fake_final_html, tmp_path):
    inputs = tmp_path / "in"
    inputs.mkdir()
    idx.write_archive_file(_TRICKY_ITEMS[:2], inputs / "1.html")
    idx.write_archive_file(_TRICKY_ITEMS[2:], inputs / "2.html")
    out = tmp_path / "merged.html"
    assert idx.main(["--merge", str(inputs / "1.html"), str(inputs / "2.html"), "-o", str(out)]) == 0
    assert idx.read_archive_data(out) == _TRICKY_ITEMS
    # wildcards are expanded (the Windows command line does not do it), in sorted order
    assert idx.main(["--merge", str(inputs / "*.html"), "-o", str(out), "--remove-preview", "true"]) == 0
    assert idx.read_archive_data(out) == [dict(item, previewData="") for item in _TRICKY_ITEMS]
    assert idx.main(["--merge", str(inputs / "missing.html"), "-o", str(out)]) == 2
    assert idx.main(["--merge", str(tmp_path / "*.htm"), "-o", str(out)]) == 2
    (inputs / "3.html").write_text("no data", encoding="utf-8")
    assert idx.main(["--merge", str(inputs / "*.html"), "-o", str(tmp_path / "x.html")]) == 1
    assert not (tmp_path / "x.html").exists()


def test_cli_needs_either_input_or_merge():
    parser = idx.build_arg_parser()
    with pytest.raises(SystemExit):
        parser.parse_args([])
    with pytest.raises(SystemExit):
        parser.parse_args(["-i", "folder", "--merge", "a.html"])
    args = parser.parse_args(["--merge", "a.html", "b.html"])
    assert args.merge == ["a.html", "b.html"] and args.remove_preview is False and not hasattr(args, "input")
    assert parser.parse_args(["-i", "folder"]).input == "folder"


_REPO = _HERE.parents[1]
_REAL_ARCHIVES = [_REPO / "shared" / "demo" / "ml-media-archive-demo.html",
                  _REPO / "web" / "src" / "test" / "resources" / "test-archive" / "ml-media-archive-test.html"]


@needs_data
def test_merge_real_archives(tmp_path):
    out = tmp_path / "merged.html"
    count, _ = idx.merge_archives(_REAL_ARCHIVES, out)
    expected = []
    for path in _REAL_ARCHIVES:  # the items, parsed here without the archive reader
        html = path.read_text(encoding="utf-8")
        arrays = [array for _, array, _ in _data_scripts(html)]
        if not arrays:  # old format: sourceData=[...] in the app script
            arrays = [re.search(r"sourceData=(\[.*?\]),DUMMY_REPLACEMENT_CONST", html, re.S).group(1)]
        expected += [item for array in arrays for item in json.loads(array)]
    assert count == len(expected) == 25
    assert idx.read_archive_data(out) == expected
    html = out.read_text(encoding="utf-8")
    assert html.count("<script>let sourceData=[") == 1
    assert "sourceData={source_data}" not in html


# --- "Everything is loaded!" (offline) notice --------------------------------
def test_load_selected_models_loads_only_the_selected_models(monkeypatch, caplog):
    reg = idx.ModelRegistry([idx.MODEL_DETR, idx.MODEL_FLORENCE], device="cpu")
    loaded = []

    def florence_fails():
        raise OSError("no connection")

    monkeypatch.setattr(reg, "_ensure_detr", lambda: loaded.append("detr"))
    monkeypatch.setattr(reg, "_ensure_owlvit", lambda: loaded.append("owlvit"))
    monkeypatch.setattr(reg, "_ensure_florence", florence_fails)
    assert reg.load_selected_models() == [idx.MODEL_FLORENCE]
    assert loaded == ["detr"]
    assert "Error during model onnx-community_Florence-2-base loading: no connection" in caplog.text


def test_offline_notice_without_a_terminal_does_not_wait(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="ml_media_archive")
    monkeypatch.setattr(idx, "_interactive_terminal", lambda: False)
    monkeypatch.setattr(idx, "wait_for_enter", lambda timeout: pytest.fail("must not wait"))
    idx.offline_notice(idx.StatusReporter(enabled=False), 420)
    text = " ".join(caplog.text.split())  # the message is wrapped into several lines
    assert ("Everything is loaded! All required model data and scripts have been loaded from the "
            "Internet (or from the local cache of an earlier run). If there is any lack of trust in "
            "this program (personally, I would not trust it :)), it is possible to disconnect from "
            "the Internet or enable airplane mode and continue working fully offline.") in text
    assert "Press Enter" not in text


def test_offline_notice_in_a_terminal_waits_for_enter(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="ml_media_archive")
    monkeypatch.setattr(idx, "_interactive_terminal", lambda: True)
    waited = []
    monkeypatch.setattr(idx, "wait_for_enter", lambda timeout: waited.append(timeout) or True)
    reporter = idx.StatusReporter(enabled=False)
    idx.offline_notice(reporter, 420)
    assert waited == [420]
    assert "Press Enter to continue (it continues by itself after 420 seconds)." in caplog.text
    assert reporter.values["current_operation"] == "Everything is loaded! Waiting for Enter"
    waited.clear()
    idx.offline_notice(reporter, 0)  # --offline-wait 0
    assert waited == []


@pytest.mark.skipif(os.name == "nt", reason="select() on a pipe works on POSIX only")
def test_wait_for_enter(monkeypatch):
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd) as reader, os.fdopen(write_fd, "w") as writer:
        monkeypatch.setattr(idx.sys, "stdin", reader)
        assert idx.wait_for_enter(0.05) is False  # nothing typed: it continues by itself
        writer.write("\n")
        writer.flush()
        assert idx.wait_for_enter(5) is True


def test_run_loads_the_models_and_shows_the_notice_before_the_files(fake_final_html, monkeypatch, tmp_path):
    events = []
    monkeypatch.setattr(idx.ModelRegistry, "load_selected_models", lambda self: events.append("models") or [])
    monkeypatch.setattr(idx, "offline_notice", lambda reporter, wait: events.append(("notice", wait)))
    monkeypatch.setattr(idx, "_index_all_files", lambda *args: events.append("files"))
    out = tmp_path / "archive.html"
    assert idx.main(["-i", str(tmp_path), "-o", str(out), "--models", "", "--offline-wait", "5"]) == 0
    assert events == ["models", ("notice", 5.0), "files"]
    assert out.is_file()


def test_run_without_all_models_shows_no_notice(fake_final_html, monkeypatch, caplog, tmp_path):
    monkeypatch.setattr(idx.ModelRegistry, "load_selected_models", lambda self: [idx.MODEL_DETR])
    monkeypatch.setattr(idx, "offline_notice", lambda reporter, wait: pytest.fail("no notice"))
    assert idx.main(["-i", str(tmp_path), "-o", str(tmp_path / "archive.html"), "--models", ""]) == 0
    assert "Not all selected ML models could be loaded (Xenova_detr-resnet-50)" in caplog.text


def test_mime_detection():
    assert idx.mime_for(Path("a.JPG")) == "image/jpeg"
    assert idx.mime_for(Path("a.mp4")) == "video/mp4"
    assert idx.mime_for(Path("a.mov")) == "video/quicktime"
    assert idx.mime_for(Path("a.txt")) is None


# --- closestCities must always be a list (the archive viewer calls .map on it) ---
def test_image_exif_closest_cities_is_list_without_gps(tmp_path):
    # An image with no readable EXIF/GPS must still produce closestCities == []
    # (never the "N/A" string), otherwise the viewer's closestCities.map(...)
    # throws and the whole grid renders empty.
    missing = tmp_path / "nope.jpg"
    exif = idx.extract_image_exif(missing)
    assert isinstance(exif["closestCities"], list)
    assert exif["closestCities"] == []


def test_video_metadata_closest_cities_is_list_without_ffprobe(tmp_path):
    missing = tmp_path / "nope.mp4"
    meta = idx.extract_video_metadata(missing)
    assert isinstance(meta["closestCities"], list)
    assert meta["closestCities"] == []
