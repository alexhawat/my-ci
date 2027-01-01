"""Every element the dashboard script looks up at load must exist in the page."""

import re
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "localci" / "static"
# Rendered by the script itself before it is looked up.
CREATED_BY_SCRIPT = {"select-visible-runs"}


def test_every_element_app_js_looks_up_is_in_index_html():
    script = "\n".join(
        (STATIC / name).read_text()
        for name in ("app.js", "dashboard-analytics.mjs", "dashboard-workflows.mjs")
    )
    page = (STATIC / "index.html").read_text()
    wanted = set(re.findall(r"\$\('([A-Za-z0-9_-]+)'\)", script))
    present = set(re.findall(r'\bid="([^"]+)"', page))
    # A missing element makes $(...).addEventListener throw at load, and the
    # dashboard then shows no repositories or pull requests at all.
    assert sorted(wanted - present - CREATED_BY_SCRIPT) == []


def test_agent_access_controls_are_present():
    page = (STATIC / "index.html").read_text()
    for element in ("integration-agent-access", "agent-access-panel", "agent-token-form"):
        assert f'id="{element}"' in page
    assert sorted(re.findall(r'name="agent-scope" value="([^"]+)"', page)) == [
        "read",
        "write-config",
        "write-runs",
    ]


# --------------------------------------------------------------------- the Lanes screen


def element(page: str, element_id: str) -> str:
    """The markup of the element with this id, up to its matching close tag."""
    start = re.search(rf'<(\w+)[^>]*\bid="{re.escape(element_id)}"', page)
    assert start, f"no element with id {element_id}"
    tag = start.group(1)
    depth, position = 0, start.start()
    for match in re.finditer(rf"<(/?){tag}\b[^>]*>", page[start.start() :]):
        depth += -1 if match.group(1) else 1
        if depth == 0:
            return page[position : start.start() + match.end()]
    raise AssertionError(f"element {element_id} is not closed")


def unlabelled_controls(markup: str) -> list[str]:
    """Inputs, selects and textareas with no label: not inside a <label>, no <label for>,
    no aria-label or aria-labelledby."""
    found = []
    for match in re.finditer(r"<(input|select|textarea)\b([^>]*)>", markup):
        attributes = match.group(2)
        if re.search(r'type="(hidden|submit|button)"', attributes):
            continue
        if re.search(r"\baria-label(ledby)?=", attributes):
            continue
        control_id = re.search(r'\bid="([^"]+)"', attributes)
        if control_id and f'for="{control_id.group(1)}"' in markup:
            continue
        before = markup[: match.start()]
        if before.rfind("<label") > before.rfind("</label>"):
            continue
        found.append(match.group(0))
    return found


def test_lanes_is_a_destination_between_pull_requests_and_run_history():
    navigation = (STATIC / "navigation.mjs").read_text()
    assert re.search(r"\blanes\s*:\s*'Lanes'", navigation)
    page = (STATIC / "index.html").read_text()
    nav = element(page, "primary-nav")
    top_level = nav.split('<details id="admin-menu"')[0]
    assert re.findall(r'data-view="([a-z]+)"', top_level) == [
        "overview",
        "prs",
        "lanes",
        "mergecraft",
        "runs",
        "logs",
    ]
    assert '<a href="?view=lanes" data-view="lanes">Lanes</a>' in top_level
    # A place to watch work, not a settings page: not in the Manage menu.
    assert 'data-view="lanes"' not in element(page, "admin-menu")


def test_the_lanes_view_section_is_present_hidden_until_routed():
    page = (STATIC / "index.html").read_text()
    section = element(page, "lanes")
    assert re.match(r'<section id="lanes" class="view" hidden>', section)
    for required in ('id="lanes-list"', 'id="lanes-status"'):
        assert required in section
    assert re.search(r'id="lanes-status"[^>]*role="status"', section)
    assert unlabelled_controls(section) == []


def test_the_repository_dialog_has_a_lanes_section_beside_automation():
    page = (STATIC / "index.html").read_text()
    buttons = re.findall(
        r'<button type="button" data-section="([a-z-]+)">([^<]+)</button>', element(page, "settings")
    )
    assert buttons[-2:] == [("auto-merge-settings", "Automation"), ("lane-settings", "Lanes")]
    dialog = element(page, "settings")
    section = element(page, "lane-settings")
    assert section in dialog
    assert "<h3>Lanes</h3>" in section
    for required in ('id="lane-rules"', 'id="lane-add"', 'id="lane-editor"', 'id="lane-advanced"'):
        assert required in section, required
    assert re.search(r'<details id="lane-advanced"(?![^>]*\bopen\b)', section), "advanced fields start closed"
    assert unlabelled_controls(section) == []


def test_every_lane_editor_field_has_contextual_help():
    page = (STATIC / "index.html").read_text()
    help_text = (STATIC / "help-content.mjs").read_text()
    section = element(page, "lane-settings")
    controls = re.findall(r'<(?:input|select|textarea)\b[^>]*\bid="([^"]+)"', section)
    assert controls, "the lanes section has its fields in the page"
    missing = [
        c
        for c in controls
        if not re.search(rf"""(['"]){re.escape(c)}\1\s*:|\b{re.escape(c)}\s*:""", help_text)
    ]
    assert missing == []


def test_the_lanes_view_has_contextual_help():
    help_text = (STATIC / "help-content.mjs").read_text()
    views = help_text.split("const views", 1)[1].split("};", 1)[0]
    assert re.search(r"\blanes\s*:\s*'[^']+'", views)


def test_the_lane_id_help_says_it_is_fixed_once_saved_and_what_removing_a_lane_does():
    help_text = (STATIC / "help-content.mjs").read_text()
    (entry,) = re.findall(r"'lane-id':'([^']+)'", help_text)
    assert "cannot be changed after saving" in entry
    assert "removing a lane releases its pull requests" in entry
    page = (STATIC / "index.html").read_text()
    assert re.search(r'id="lane-id"[^>]*aria-describedby="[^"]*\blane-id-hint\b', page)
    assert re.search(r'id="lane-id-hint"[^>]*hidden', page)


def test_lane_refusals_have_a_live_region_in_the_page_from_the_start():
    page = (STATIC / "index.html").read_text()
    section = element(page, "lanes")
    assert re.search(r'<p id="lanes-announce"[^>]*role="status"[^>]*></p>', section)


def test_sign_out_uses_no_literal_colour():
    css = (STATIC / "shell.css").read_text()
    rules = re.findall(r"#logout-dashboard(?::hover)?\{([^}]*)\}", css)
    assert rules
    assert not any(re.search(r"#[0-9a-fA-F]{3,8}\b|rgb\(", rule) for rule in rules)


# ------------------------------------------------------------------- the mergeCraft tab


def test_the_mergecraft_link_sits_after_lanes_and_is_hidden_in_the_served_file():
    page = (STATIC / "index.html").read_text()
    nav = element(page, "primary-nav")
    top_level = nav.split('<details id="admin-menu"')[0]
    assert re.findall(r'data-view="([^"]+)"', top_level) == [
        "overview",
        "prs",
        "lanes",
        "mergecraft",
        "runs",
        "logs",
    ]
    link = re.search(r'<a[^>]*data-view="mergecraft"[^>]*>', page)
    assert link and "hidden" in link.group(0)
    assert "?view=mergecraft" in link.group(0)


def test_the_mergecraft_view_section_is_present_hidden_until_routed():
    page = (STATIC / "index.html").read_text()
    section = element(page, "mergecraft")
    assert re.match(r'<section id="mergecraft" class="view" hidden>', section)
    for element_id in ("mergecraft-status", "mergecraft-panel", "mergecraft-list", "mergecraft-banner"):
        assert f'id="{element_id}"' in section
    assert "my-ci does not review this repository; nothing can be saved from here" in section


def test_the_key_dialog_has_a_labelled_password_field():
    page = (STATIC / "index.html").read_text()
    dialog = element(page, "mergecraft-key-dialog")
    assert re.search(r'<label for="mergecraft-key-value"', dialog)
    field = re.search(r'<input[^>]*id="mergecraft-key-value"[^>]*>', dialog)
    assert field
    assert 'type="password"' in field.group(0)
    assert 'autocomplete="off"' in field.group(0)
    assert 'id="mergecraft-key-name"' in dialog
    assert 'id="mergecraft-key-cancel"' in dialog
    assert 'id="mergecraft-key-save"' in dialog


def test_the_confirmation_has_a_hidden_details_pre():
    page = (STATIC / "index.html").read_text()
    dialog = element(page, "confirm-action")
    assert re.search(r'<pre id="confirmation-details"[^>]*hidden[^>]*></pre>', dialog)


def test_the_configure_dialog_shows_the_summary_and_the_edit_link():
    page = (STATIC / "index.html").read_text()
    section = element(page, "repo-mergecraft")
    assert 'id="repo-mergecraft-summary"' in section
    link = re.search(r'<a[^>]*id="repo-mergecraft-edit"[^>]*>', section)
    assert link
    assert 'data-view="mergecraft"' in link.group(0)
    assert 'href="?view=mergecraft"' in link.group(0)
    assert "Edit in mergeCraft" in section


def test_the_static_markup_has_no_iframe():
    page = (STATIC / "index.html").read_text()
    assert "<iframe" not in page


def hyphen(*parts: str) -> str:
    return "-".join(parts)


def test_the_retired_dialog_editor_markup_help_styles_and_script_are_removed():
    page = (STATIC / "index.html").read_text()
    for element_id in (
        hyphen("pipeline", "graph"),
        hyphen("add", "reviewer"),
        hyphen("slot", "editor"),
    ):
        assert f'id="{element_id}"' not in page
    assert "Reviewer pipeline" not in page
    assert not (STATIC / f"{hyphen('pipeline')}.mjs").exists()

    help_text = (STATIC / "help-content.mjs").read_text()
    for key in (
        hyphen("slot", "editor"),
        hyphen("add", "reviewer"),
        hyphen("slot", "label"),
        hyphen("slot", "model"),
        hyphen("slot", "chain"),
        hyphen("slot", "position"),
        hyphen("slot", "key"),
        hyphen("slot", "value"),
        hyphen("remove", "slot"),
        hyphen("slot", "form"),
        "Reviewer pipeline",
    ):
        assert f"'{key}'" not in help_text, key

    css = (STATIC / "style.css").read_text()
    for selector in (
        "#" + hyphen("pipeline", "graph"),
        ".pipeline-" + "row",
        ".pipeline-" + "heading",
        ".pipeline-" + "node",
        "#" + hyphen("slot", "editor"),
        "#" + hyphen("slot", "error"),
    ):
        assert selector not in css, selector

    script = (STATIC / "app.js").read_text()
    for name in (
        "pipeline" + "Editor",
        "place" + "Slot",
        "isV1" + "Expressible",
        "to" + "Chains",
        "pipeline.mjs",
    ):
        assert name not in script, name


def test_base_credentials_stays_in_the_dialog_without_the_editor_sentence():
    page = (STATIC / "index.html").read_text()
    assert 'id="base-credentials"' in page
    assert "Credentials staged in the pipeline editor apply with repository settings" not in page
