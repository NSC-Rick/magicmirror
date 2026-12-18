"""Voice Activation Rule editing — Studio form (Edit/Cancel) and the
runtime upsert contract it depends on.

Regression cover for the Sprint edit enhancement: an Edit button
populates the form with the existing rule, the Rule ID is locked
read-only, the heading/button switch to edit mode, Cancel resets the
form, and saving an existing id never creates a duplicate (the
runtime upserts by id).
"""

import re

AUTH = {"Authorization": "Bearer test-token"}


# -- Studio page (interaction.html) ---------------------------------------------


def _page(client):
    r = client.get("/interaction/")
    assert r.status_code == 200
    return r.get_data(as_text=True)


def test_edit_button_rendered_in_rule_rows(client):
    html = _page(client)
    assert "editRule('" in html
    # sits alongside the existing enable/disable + delete controls
    assert "toggleRule('" in html and "delRule('" in html


def test_form_has_title_save_and_cancel_controls(client):
    html = _page(client)
    assert 'id="ruleFormTitle"' in html
    assert 'id="ruleSaveBtn"' in html
    assert 'id="ruleCancelBtn"' in html
    assert 'onclick="cancelRuleEdit()"' in html
    # cancel starts hidden, shown only in edit mode
    m = re.search(r'<button[^>]*id="ruleCancelBtn"[^>]*>', html)
    assert m and "display:none" in m.group(0)


def test_edit_mode_strings_present(client):
    html = _page(client)
    assert "Edit Voice Activation Rule" in html
    assert "Update Rule" in html
    assert "Add Voice Activation Rule" in html


def test_edit_populates_and_locks_rule_id(client):
    html = _page(client)
    assert "function editRule(" in html
    # the id is preserved + locked during editing
    assert re.search(r"rule_id'\)\.readOnly\s*=\s*true", html)


def test_cancel_resets_form_and_unlocks_id(client):
    html = _page(client)
    assert "function cancelRuleEdit(" in html
    assert re.search(r"rule_id'\)\.readOnly\s*=\s*false", html)
    # cancel restores add-mode heading + button label
    assert "editingRuleId = null" in html


def test_edit_populates_all_rule_fields(client):
    """Every form field the save path reads is populated by editRule —
    a missed field silently corrupts the stored rule on update."""
    html = _page(client)
    body = re.search(r'function editRule\(.*?\n}', html, re.S)
    assert body, "editRule function missing"
    for fid in ("rule_name", "rule_id", "rule_phrase", "rule_phrases",
                "rule_match", "rule_fuzzy", "rule_conf", "rule_cooldown",
                "rule_state", "rule_exp", "rule_exp_free",
                "rule_enabled"):
        assert f"$('{fid}')" in body.group(0), fid


def test_save_resets_to_add_mode_after_update(client):
    """After a successful save the form returns to add mode — leaving
    edit state armed risks a second save mutating the wrong rule."""
    html = _page(client)
    save = re.search(r'async function saveRule\(.*?\n}', html, re.S)
    assert save and "cancelRuleEdit()" in save.group(0)


def test_edit_update_merges_stored_rule(client):
    """Commissioning defect guard: saving a rule built only from form
    fields drops `group` (the summoning sequence spec), `scene_id`,
    `allow_partial` and `priority` — the runtime validates absent keys
    to defaults. In edit mode saveRule must merge over the stored
    rule so unmanaged fields survive."""
    html = _page(client)
    save = re.search(r'async function saveRule\(.*?\n}', html, re.S)
    assert save, "saveRule missing"
    body = save.group(0)
    assert "editingRuleId" in body
    assert "Object.assign" in body, \
        "edit save must merge the stored rule, not post a bare form"


def test_rule_with_group_spec_survives(runtime_client):
    """The stored contract the merge protects: a rule carrying a group
    spec round-trips through /speech/rules with the spec intact —
    the panel's data source."""
    _post_rule(runtime_client, _mk_rule(
        group={"id": "summoning", "members": ["exp-1", "exp-2"],
               "mode": "ordered", "cooldown_s": 120}))
    r = next(x for x in _get_rules(runtime_client)
             if x["id"] == "edit-me")
    assert r["group"]["id"] == "summoning"
    assert r["group"]["members"] == ["exp-1", "exp-2"]
    assert r["group"]["mode"] == "ordered"
    runtime_client.delete("/api/v1/speech/rules/edit-me", headers=AUTH)


# -- runtime upsert contract (what the form submits to) --------------------------


def _mk_rule(**over):
    r = {"id": "edit-me", "name": "Edit Me",
         "phrase": "magic mirror awaken", "experience_id": "exp-1",
         "match": "fuzzy", "fuzzy_threshold": 0.75,
         "cooldown_s": 30, "enabled": True}
    r.update(over)
    return r


def _post_rule(runtime_client, rule):
    return runtime_client.post("/api/v1/speech/rules",
                               json={"rule": rule}, headers=AUTH)


def _get_rules(runtime_client):
    r = runtime_client.get("/api/v1/speech/rules", headers=AUTH)
    assert r.status_code == 200
    return r.get_json()["data"]["rules"]


def test_update_same_id_does_not_duplicate(runtime_client):
    """The core edit invariant: saving an existing id replaces the
    rule — rule count unchanged, new values applied."""
    _post_rule(runtime_client, _mk_rule())
    before = _get_rules(runtime_client)
    n_before = len([r for r in before if r["id"] == "edit-me"])
    assert n_before == 1
    # "edit" — same id, changed fields (what the Edit form submits)
    r = _post_rule(runtime_client, _mk_rule(
        phrase="mirror mirror summon santa",
        phrases=["bring us santa claus"], cooldown_s=45,
        enabled=False, required_state="idle"))
    assert r.status_code == 200
    after = _get_rules(runtime_client)
    same = [x for x in after if x["id"] == "edit-me"]
    assert len(same) == 1, "update created a duplicate rule"
    assert len(after) == len(before)
    upd = same[0]
    assert upd["phrase"] == "mirror mirror summon santa"
    assert upd["phrases"] == ["bring us santa claus"]
    assert upd["cooldown_s"] == 45
    assert upd["enabled"] is False
    assert upd["required_state"] == ["idle"]
    # cleanup
    runtime_client.delete("/api/v1/speech/rules/edit-me", headers=AUTH)


def test_update_preserves_server_normalized_fields(runtime_client):
    """Edit round-trip: the stored normalized rule must survive an
    update unchanged where the form doesn't touch it."""
    _post_rule(runtime_client, _mk_rule())
    orig = next(r for r in _get_rules(runtime_client)
                if r["id"] == "edit-me")
    # update only the phrase — other normalized fields persist
    _post_rule(runtime_client, _mk_rule(phrase="mirror mirror awake",
                                        scene_id=orig["scene_id"]))
    upd = next(r for r in _get_rules(runtime_client)
               if r["id"] == "edit-me")
    assert upd["match"] == orig["match"]
    assert upd["fuzzy_threshold"] == orig["fuzzy_threshold"]
    assert upd["experience_id"] == orig["experience_id"]
    runtime_client.delete("/api/v1/speech/rules/edit-me", headers=AUTH)


def test_update_still_validates(runtime_client):
    """Edit path keeps validation — a corrupted edit payload is
    rejected, not stored."""
    _post_rule(runtime_client, _mk_rule())
    r = _post_rule(runtime_client, _mk_rule(phrase="",
                                            experience_id=""))
    assert r.status_code == 400
    # stored rule untouched by the rejected update
    kept = next(r for r in _get_rules(runtime_client)
                if r["id"] == "edit-me")
    assert kept["phrase"] == "magic mirror awaken"
    runtime_client.delete("/api/v1/speech/rules/edit-me", headers=AUTH)
