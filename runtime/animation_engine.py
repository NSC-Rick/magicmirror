"""Character animation engine — coordinated clip sequencing per state.

A deployed character profile looks like:

    {
      "character_id": "persophany",
      "transition": "direct_cut",           # default transition type
      "selection": {"idle": "weighted_random", "awakening": "sequential"},
      "library": {
        "awakening": [{"asset_id": "...", "weight": 1, "repeat": 1}],
        "idle":      [{"asset_id": "...", "weight": 3}, {"asset_id": "..."}],
        ...
      },
      "lighting": {"AWAKENING": {"scene": "awaken_ramp", "zone": "halo"}, ...}
    }

Mapping of runtime states → animation categories lives in
shared.constants.ANIMATION_LIFECYCLE. Missing categories fall back through
ANIMATION_FALLBACKS, so an incomplete library never breaks a character.

Seamlessness: all clips play on the persistent libvlc surface — no window
recreation, no desktop exposure, no black flash between clips. `fade_black`
inserts a short black-frame gap; `crossfade` is documented unsupported on
this single-surface backend.
"""

import random
import threading
import time

from shared import constants as C


class AnimationEngine:
    def __init__(self, state_machine, media_engine, event_log, asset_manager,
                 esp32=None):
        self.sm = state_machine
        self.media = media_engine
        self.log = event_log
        self.assets = asset_manager
        self.esp32 = esp32
        self.profiles = {}          # character_id -> profile dict
        self._seq = {}              # (char, category) -> next index
        self._interrupt = threading.Event()
        self._playing_cat = None
        self._suspended = False     # manual playback / experience in control
        self._last_asset = {}       # (char, category) -> asset_id (avoid repeats)

    # -- profile management -------------------------------------------------

    def deploy_profile(self, profile):
        cid = profile.get("character_id")
        if not cid:
            raise ValueError("profile requires character_id")
        profile.setdefault("transition", C.TRANSITION_DIRECT)
        profile.setdefault("selection", {})
        profile.setdefault("library", {})
        profile.setdefault("lighting", {})
        self.profiles[cid] = profile
        return profile

    def remove_profile(self, character_id):
        return self.profiles.pop(character_id, None) is not None

    def get_profile(self, character_id):
        return self.profiles.get(character_id)

    # -- selection -----------------------------------------------------------

    def _pick(self, profile, category):
        entries = (profile["library"].get(category) or [])
        entries = [e for e in entries if e.get("asset_id")]
        if not entries:
            return None
        return self._pick_entries(profile, category, entries)

    def _is_enabled(self, asset_id):
        """Deployed meta carries 'enabled' — disabled assets are excluded
        from automatic/random selection (they may still be played
        explicitly by asset_id)."""
        entry = self.assets.get(asset_id) or {}
        return (entry.get("meta") or {}).get("enabled", True) not in (
            False, "false", "0", 0)

    def _pick_entries(self, profile, category, entries, mode=None):
        mode = mode or profile["selection"].get(category, "sequential")
        key = (profile["character_id"], category)
        entries = [e for e in entries if self._is_enabled(e["asset_id"])]
        if not entries:
            return None
        if len(entries) > 1:
            last = self._last_asset.get(key)
            pool = [e for e in entries if e["asset_id"] != last] or entries
        else:
            pool = entries
        if mode == "random":
            pick = random.choice(pool)
        elif mode == "weighted_random":
            weights = [max(1, int(e.get("weight", 1))) for e in pool]
            pick = random.choices(pool, weights=weights, k=1)[0]
        else:  # sequential
            idx = self._seq.get(key, 0) % len(pool)
            self._seq[key] = idx + 1
            pick = pool[idx]
        self._last_asset[key] = pick["asset_id"]
        return pick

    def _resolve(self, profile, category, depth=0):
        """Follow fallback chain for missing categories."""
        if depth > 4:
            return None, None
        pick = self._pick(profile, category)
        if pick:
            return pick, category
        for alt in C.ANIMATION_FALLBACKS.get(category, []):
            pick = self._pick(profile, alt)
            if pick:
                return pick, alt
        return None, None

    def reconcile_asset_meta(self, asset_id, meta):
        """After a deployed asset's metadata changes, move or drop stale
        profile-library entries so the next pick can't select it under the
        wrong category/character. Entries preserved under the new category
        keep their weight/repeat."""
        new_cat = (meta or {}).get("category") or ""
        new_char = (meta or {}).get("character_id") or None
        changes = []
        for cid, profile in self.profiles.items():
            lib = profile.get("library") or {}
            carry = []
            for cat, entries in lib.items():
                for e in list(entries):
                    if e.get("asset_id") != asset_id:
                        continue
                    if new_char and cid != new_char:
                        entries.remove(e)
                        changes.append(f"removed from {cid}/{cat} "
                                       "(character changed)")
                    elif cat != new_cat:
                        entries.remove(e)
                        carry.append(e)
                        changes.append(f"moved {cid}/{cat} -> "
                                       f"{cid}/{new_cat or '(none)'}")
            if carry and new_cat and (not new_char or cid == new_char):
                lib.setdefault(new_cat, []).extend(carry)
        if changes:
            self.log.log("animation_step",
                         f"profile reconcile for {asset_id}: "
                         + "; ".join(changes))
        return {"reconciled": changes}

    # -- manual category trigger (Character Control Center) -------------------
    #
    # Trigger a single animation category on demand, outside the lifecycle.
    # Auto selection reuses the deployed profile's library + selection mode;
    # when the profile has no entries for the category, on-device assets whose
    # stored meta carries the same category are used (deployment tags assets
    # with character_id + category). The same-category pool never substitutes
    # assets belonging to another character, and never silently substitutes a
    # different category — the caller wants to exercise *this* category.

    def _category_pool(self, profile, category, character_id):
        entries = list((profile or {}).get("library", {}).get(category) or [])
        seen = {e.get("asset_id") for e in entries if e.get("asset_id")}
        for a in self.assets.list():
            meta = a.get("meta") or {}
            if meta.get("category") != category:
                continue
            if a["asset_id"] in seen:
                continue
            if meta.get("enabled", True) in (False, "false", "0", 0):
                continue
            cid = meta.get("character_id")
            if character_id and cid and cid != character_id:
                continue
            entries.append({"asset_id": a["asset_id"]})
            seen.add(a["asset_id"])
        return [e for e in entries if e.get("asset_id")]

    def trigger_category(self, category, character_id=None, asset_id=None,
                         loop=False, selection=None, corr=None,
                         internal=False, dialogue=None, exec_id=None):
        """Play one clip for `category`. Returns a result dict; `played`
        reports what actually went to the surface (or the refusal reason).
        selection='random' forces a random pick; default (None) uses the
        profile's configured selection mode (auto)."""
        if self.sm.state == C.STATE_MAINTENANCE:
            return {"triggered": False, "category": category,
                    "error": "in maintenance mode"}
        profile = self.profiles.get(character_id) if character_id else None
        if asset_id:
            pick, used_cat = {"asset_id": asset_id}, category
        else:
            pool = self._category_pool(profile, category, character_id)
            if not pool:
                return {"triggered": False, "category": category,
                        "error": "no deployed assets for category"}
            pick = self._pick_entries(
                profile or {"character_id": character_id or "",
                            "selection": {}}, category, pool,
                mode="random" if selection == "random" else None)
            used_cat = category
        path = self.assets.path_for(pick["asset_id"])
        if not path:
            return {"triggered": False, "category": category,
                    "asset_id": pick["asset_id"],
                    "error": "asset missing on device"}
        entry = self.assets.get(pick["asset_id"]) or {}
        meta = dict(entry.get("meta") or {})
        if dialogue is not None:
            # cue-declared dialogue outranks the asset's own flag —
            # it decides whether embedded audio suppresses detection
            meta["dialogue"] = bool(dialogue)
        asset_name = meta.get("name") or pick["asset_id"]
        use_loop = bool(loop) or bool(pick.get("loop"))
        self._playing_cat = used_cat
        self.log.log("animation_step",
                     f"manual trigger: {pick['asset_id']} ({used_cat})",
                     correlation_id=corr,
                     data={"loop": use_loop, "category": used_cat})
        self.media.play(path, loop=use_loop, meta=meta,
                        asset_id=pick["asset_id"], asset_name=asset_name,
                        end_black=(not use_loop) and not internal,
                        category=used_cat, exec_id=exec_id)
        return {"triggered": True, "category": used_cat,
                "asset_id": pick["asset_id"], "asset_name": asset_name,
                "loop": use_loop}

    # -- lifecycle ------------------------------------------------------------

    def suspend(self, suspended=True):
        """Manual playback / experiences take control; state transitions stop
        auto-driving animation until resumed."""
        self._suspended = suspended
        if suspended:
            self.interrupt()

    def interrupt(self):
        self._interrupt.set()

    def resume_animation(self):
        self._suspended = False
        self._interrupt.clear()

    def on_state_entered(self, state, character_id, corr=None):
        """Called by the runtime on every state transition. Drives media +
        lighting for lifecycle states; ignores states outside the lifecycle."""
        if self._suspended or self.sm.state == C.STATE_MAINTENANCE:
            return
        spec = C.ANIMATION_LIFECYCLE.get(state)
        profile = self.profiles.get(character_id) if character_id else None
        if spec is None:
            if state == C.STATE_DORMANT:
                self.media.black()
            return
        self._apply_lighting(profile, state, corr)
        if not profile:
            return
        self._interrupt.clear()
        self._run_state(state, spec, profile, character_id, corr)

    def _apply_lighting(self, profile, state, corr=None):
        if not self.esp32 or not profile:
            return
        cue = (profile.get("lighting") or {}).get(state)
        if not cue:
            return
        try:
            self.esp32.send("set_scene", zone=cue.get("zone"),
                          params={k: v for k, v in cue.items() if k != "zone"},
                          corr=corr)
        except Exception as e:
            self.log.log("esp32_event", f"lighting cue failed: {e}",
                         severity="warning")

    def _run_state(self, state, spec, profile, character_id, corr):
        category = spec["category"]
        pick, used_cat = self._resolve(profile, category)
        if not pick:
            # No media anywhere up the fallback chain — stay black, still
            # advance the lifecycle so the character keeps functioning.
            self.log.log("animation_step",
                         f"no media for {category}; skipping",
                         severity="warning")
            self.media.black()
            self._schedule_next(state, spec, profile, character_id, corr,
                                delay=0.5)
            return
        path = self.assets.path_for(pick["asset_id"])
        if not path:
            self.log.log("runtime_error",
                         f"asset {pick['asset_id']} not on device",
                         severity="warning")
            self._schedule_next(state, spec, profile, character_id, corr,
                                delay=0.5)
            return

        entry = self.assets.get(pick["asset_id"]) or {}
        meta = dict(entry.get("meta") or {})
        asset_name = meta.get("name") or pick["asset_id"]
        loop = bool(spec.get("loop")) or bool(pick.get("loop"))
        self._playing_cat = used_cat
        self._transition_gap(profile)
        self.log.log("animation_step",
                     f"{state}: play {pick['asset_id']} ({used_cat})",
                     correlation_id=corr,
                     data={"loop": loop, "category": used_cat})
        handle = self.media.play(
            path, loop=loop, meta=meta,
            asset_id=pick["asset_id"], asset_name=asset_name,
            end_black=False)
        repeat = int(pick.get("repeat", 1) or 1)

        def watcher():
            nonlocal handle
            remaining = max(1, repeat)
            while not self._interrupt.is_set():
                result = handle.wait(cancel_event=self._interrupt)
                if self._interrupt.is_set() or result != "done":
                    return
                if handle.error:
                    self.log.log("playback_failed",
                                 f"clip failed: {handle.error}",
                                 severity="error")
                    self._schedule_next(state, spec, profile, character_id,
                                        corr, delay=0.3)
                    return
                remaining -= 1
                if remaining <= 0 and not loop:
                    break
                if loop or remaining > 0:
                    handle = self.media.play(
                        path, loop=loop, meta=meta,
                        asset_id=pick["asset_id"], asset_name=asset_name,
                        end_black=False)
                    continue
            # clip finished — drive the lifecycle forward
            if not self._interrupt.is_set():
                self._advance(state, spec, character_id)

        threading.Thread(target=watcher, daemon=True).start()

    def _transition_gap(self, profile):
        """fade_black inserts a brief black gap; direct/matched do nothing
        (matched relies on Flow-authored matching end/start frames)."""
        if profile.get("transition") == C.TRANSITION_FADE_BLACK:
            self.media.black()
            time.sleep(0.25)
        elif profile.get("transition") == C.TRANSITION_CROSSFADE:
            self.log.log("animation_step",
                         "crossfade requested — unsupported on single-surface "
                         "backend; using direct cut", severity="warning")

    def _advance(self, state, spec, character_id):
        nxt = spec.get("next")
        if not nxt:
            return
        try:
            if self.sm.can(nxt):
                self.sm.transition(nxt, "animation complete")
            else:
                self.sm.force(nxt, "animation complete (forced)")
        except Exception as e:
            self.log.log("runtime_error", f"lifecycle advance failed: {e}",
                         severity="error")

    def _schedule_next(self, state, spec, profile, character_id, corr, delay):
        def go():
            time.sleep(delay)
            if not self._interrupt.is_set():
                self._advance(state, spec, character_id)
        threading.Thread(target=go, daemon=True).start()

    # -- introspection ----------------------------------------------------------

    def status(self):
        return {
            "profiles": list(self.profiles.keys()),
            "playing_category": self._playing_cat,
            "suspended": self._suspended,
        }
