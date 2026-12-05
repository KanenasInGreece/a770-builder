#!/usr/bin/env python3
"""Decisions for a newer build. The command itself is tested in test_engine_check_command.py."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness"))

import engine_check  # noqa: E402
import live_backend  # noqa: E402


def _sit(**overrides):
    sit = {
        "name": "example",
        "row": {"model": "model.gguf", "engine": "llama.cpp"},
        "kind": "lock",
        "label": "",
        "recipe": "llama-vulkan",
        "build": "b99999",
        "tested": {"build": "b10805"},
        "match": False,
        "check": None,
        "accepted": False,
        "lock": {},
        "key": "card|display|example|b99999|missing",
    }
    sit.update(overrides)
    return sit


def _decide(sit, **kwargs):
    args = {"intent": "serve", "accept": False, "override": False, "attached": False}
    args.update(kwargs)
    return engine_check.decide(sit, **args)


def test_a_field_present_on_only_one_side_does_not_differ():
    assert engine_check.builds_match({"build": "b1"}, {"build": "b1"})
    assert engine_check.builds_match({"build": "b1", "commit": "abc"}, {"build": "b1"})
    assert engine_check.builds_match(
        {"build": "b1", "base_digest": "sha256:" + "ab" * 32},
        {"build": "b1"},
    )
    full = "9a278b02b" + ("f" * 31)
    assert engine_check.builds_match(
        {"build": "b1", "commit": full},
        {"build": "b1", "commit": "9a278b02b"},
    )
    assert not engine_check.builds_match(
        {"build": "b1", "commit": "aaaa"},
        {"build": "b1", "commit": "bbbb"},
    )
    assert not engine_check.builds_match(
        {"build": "b1", "base_digest": "sha256:" + "ab" * 32},
        {"build": "b1", "base_digest": "sha256:" + "cd" * 32},
    )
    installed = engine_check._triple("b1", {"commit": ""})
    tested = engine_check._triple("b1", {})
    assert installed == {"build": "b1"}
    assert engine_check.builds_match(installed, tested)


def test_matching_build_proceeds_with_no_label():
    proceed, label, refusal = _decide(_sit(build="b10805", match=True))
    assert proceed
    assert label == ""
    assert refusal == ""


def test_a_differing_build_that_was_never_checked_is_refused():
    proceed, label, refusal = _decide(_sit())
    assert not proceed
    assert "newer build b99999" in label
    assert "local-build.sh check example" in refusal
    assert "--accept-build" in refusal


def test_acceptance_proceeds_and_a_failed_check_still_blocks():
    accepted, label, refusal = _decide(_sit(accepted=True))
    assert accepted and refusal == ""
    assert "accepted, not checked" in label
    blocked, failed_label, failed = _decide(_sit(
        accepted=True,
        check={"status": "failed", "failing_step": "depth"},
    ))
    assert not blocked
    assert "check failed at depth" in failed_label
    assert "--override-check" in failed
    again, over_label, over_refusal = _decide(
        _sit(accepted=True, check={"status": "failed", "failing_step": "depth"}),
        override=True,
    )
    assert again and over_refusal == ""
    assert "override" in over_label


def test_accept_flag_does_not_clear_a_failed_check():
    proceed, _label, refusal = _decide(
        _sit(check={"status": "failed", "failing_step": "load"}),
        accept=True,
    )
    assert not proceed
    assert "check failed at load" in refusal


def test_a_passing_check_on_a_differing_build_is_labelled_and_allowed():
    proceed, label, refusal = _decide(_sit(check={"status": "passed", "checked_at": "2026-01-01T00:00:00Z"}))
    assert proceed and refusal == ""
    assert "checked on b99999, kit not rerun" in label


def test_a_failed_check_on_a_matching_build_is_labelled_and_allowed():
    proceed, label, refusal = _decide(_sit(
        build="b10805",
        match=True,
        check={"status": "failed", "failing_step": "tool-call"},
    ))
    assert proceed
    assert refusal == ""
    assert "check failed at tool-call" in label


def test_legacy_and_absent_state_are_not_gated():
    legacy, legacy_label, legacy_refusal = _decide(_sit(
        kind="legacy", label=engine_check.LEGACY_LABEL, match=False, build="",
    ))
    assert legacy and legacy_refusal == ""
    assert legacy_label == engine_check.LEGACY_LABEL
    ready, ready_label, ready_refusal = _decide(_sit(kind="legacy", label="", build=""))
    assert ready and ready_label == "" and ready_refusal == ""
    none, none_label, none_refusal = _decide(_sit(kind="none", label="", build=""))
    assert none and none_label == "" and none_refusal == ""


def test_an_image_override_proceeds_and_a_check_of_it_does_not():
    sit = _sit(kind="env", label="engine state bypassed (A770B_LLAMA_IMAGE)", build="")
    proceed, label, refusal = _decide(sit)
    assert proceed and refusal == ""
    assert "engine state bypassed (A770B_LLAMA_IMAGE)" in label
    checked, checked_label, checked_refusal = _decide(sit, intent="check")
    assert not checked
    assert "Unset the image variable" in checked_refusal
    assert "A770B_LLAMA_IMAGE" in checked_label


def test_an_attached_run_is_not_gated():
    proceed, label, refusal = _decide(_sit(), intent="run", attached=True)
    assert proceed and refusal == ""
    assert "newer build b99999" in label


def test_check_itself_may_start_a_differing_lock_build():
    proceed, _label, refusal = _decide(_sit(), intent="check")
    assert proceed and refusal == ""
    missing, _label, why = _decide(_sit(kind="none"), intent="check")
    assert not missing
    assert "engines.lock.json" in why


def test_override_lets_a_never_checked_differing_build_run_labelled():
    proceed, label, refusal = _decide(_sit(), override=True)
    assert proceed and refusal == ""
    assert "newer build b99999" in label
    assert "override" in label


def test_the_live_sidecar_keys_do_not_grow():
    assert live_backend.KEYS == ("card", "backend", "mode", "model", "profile", "pid")


def test_an_unmapped_running_image_is_one_sentence():
    proceed, label, refusal = _decide(_sit(kind="unmapped"))
    assert proceed and refusal == ""
    assert label == "running image does not match engines.lock.json"


def test_measure_is_not_refused_on_a_differing_build():
    proceed, label, refusal = _decide(_sit(), intent="measure")
    assert proceed and refusal == ""
    assert "newer build b99999" in label
    assert "measurement skipped the gate" in label
    assert "passed over" not in label


def test_measure_says_when_a_failed_check_is_passed_over():
    proceed, label, refusal = _decide(
        _sit(check={"status": "failed", "failing_step": "depth"}),
        intent="measure",
    )
    assert proceed and refusal == ""
    assert "check failed at depth" in label
    assert "measurement skipped the gate" in label
    assert "a failed check was passed over" in label


def test_measure_of_a_matching_build_does_not_say_the_gate_was_skipped():
    proceed, label, refusal = _decide(_sit(build="b10805", match=True), intent="measure")
    assert proceed and label == "" and refusal == ""


def test_requests_without_max_prompt_tokens_get_the_same_generation_room():
    row = {
        "ctx": 262144,
        "useful_ctx": 262144,
        "thinking": {"mode": "on", "budget": 8192},
        "reasoning": "on",
    }
    bare = engine_check._depth_target(row)
    named = engine_check._depth_target({
        **row,
        "requests": {"max_completion_tokens": 64, "length_stops": 0},
    })
    assert named == bare
    assert named == 100000
    assert named < row["ctx"]


def test_the_qualify_offer_names_the_profile_and_an_engine_qualify_accepts():
    text = engine_check.refusal_text(_sit(name="qwen38-27b-exl3-4bpw-vllm", row={
        "model": "Qwen3.8-27B-exl3-4.00bpw",
        "engine": "vllm",
    }))
    assert "qualify start --engine vllm --model qwen38-27b-exl3-4bpw-vllm" in text
    assert "Qwen3.8-27B-exl3-4.00bpw" not in text.split("qualify", 1)[1]
    assert "--override-check" in text


def test_a_name_absent_from_the_registry_is_not_gated(tmp_path):
    registry = tmp_path / "profiles.json"
    registry.write_text('{"profiles": {"kept": {}}}\n', encoding="utf-8")
    sit = engine_check.assess("candidate", {"A770B_PROFILES_FILE": str(registry)})
    proceed, label, refusal = _decide(sit)
    assert sit["kind"] == "none"
    assert proceed and label == "" and refusal == ""
