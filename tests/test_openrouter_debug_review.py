"""Unit tests for scripts/openrouter_debug_review.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
if "scripts" in sys.modules and not getattr(sys.modules["scripts"], "__file__", None):
    sys.modules.pop("scripts", None)

from scripts import openrouter_debug_review as odr  # noqa: E402


def test_load_env_file_parses_spaces_quotes_and_inline_comments(tmp_path: Path):
    env = tmp_path / ".env"
    env.write_text(
        "# comment\n"
        "OPENROUTER_API_KEY = 'sk-or-test-123' # inline comment\n"
        "DEBUG_REVIEW_MODEL = anthropic/claude-sonnet-5.5\n"
        'DEBUG_REVIEW_MODEL2 = "anthropic/claude-opus-5.5"\n',
        encoding="utf-8",
    )
    parsed = odr.load_env_file(env)
    assert parsed["OPENROUTER_API_KEY"] == "sk-or-test-123"
    assert parsed["DEBUG_REVIEW_MODEL"] == "anthropic/claude-sonnet-5.5"
    assert parsed["DEBUG_REVIEW_MODEL2"] == "anthropic/claude-opus-5.5"


def test_build_chat_payload_enforces_lowest_price_routing():
    payload = odr.build_chat_payload(
        model="anthropic/claude-sonnet-5.5",
        system_prompt="sys",
        user_prompt="usr",
        use_floor=False,
    )
    assert payload["model"] == "anthropic/claude-sonnet-5.5"
    assert payload["provider"] == {"sort": "price", "allow_fallbacks": True}
    assert payload["reasoning"] == {"effort": "medium"}
    assert payload["usage"] == {"include": True}

    low_payload = odr.build_chat_payload(
        model="anthropic/claude-sonnet-5.5",
        system_prompt="sys",
        user_prompt="usr",
        reasoning_effort="low",
    )
    assert low_payload["reasoning"] == {"effort": "low"}

    floor_payload = odr.build_chat_payload(
        model="anthropic/claude-sonnet-5.5",
        system_prompt="sys",
        user_prompt="usr",
        use_floor=True,
    )
    assert floor_payload["model"] == "anthropic/claude-sonnet-5.5:floor"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Nhìn chung ổn.\nKết luận: **ĐỒNG Ý**", "ĐỒNG Ý"),
        ("Thiếu edge case.\nKết luận cuối: SỬA", "SỬA"),
        ("Sai giả định gốc.\nKết luận: `BÁC BỎ`", "BÁC BỎ"),
        ("Còn thiếu log.\nKết luận cuối: THIẾU_BẰNG_CHỨNG", "THIẾU_BẰNG_CHỨNG"),
        ("Không rõ kết luận", "KHÔNG_RÕ"),
    ],
)
def test_extract_verdict(text: str, expected: str):
    assert odr.extract_verdict(text) == expected


def test_extract_verdict_strict_nonce_and_needs_parsing():
    nonce = "a1b2c3d4e5f60718"
    body = (
        "Trong thân bài có nhắc chữ SỬA nhưng đó không phải kết luận.\n"
        f"<<<NEEDS:{nonce}\n"
        '{"v":1,"needs":[{"id":"n1","type":"file","path":"src/a.py","lines":[1,10],"reason":"check"}]}\n'
        f"NEEDS:{nonce}>>>\n"
        f"@@VERDICT:{nonce} THIẾU_BẰNG_CHỨNG@@"
    )
    assert odr.verify_verdict_nonce(body, nonce) is True
    assert odr.extract_verdict(body, expected_nonce=nonce) == "THIẾU_BẰNG_CHỨNG"
    assert odr.extract_verdict(body, expected_nonce="0000000000000000") == "KHÔNG_RÕ"
    needs = odr.extract_needs(body, expected_nonce=nonce)
    assert len(needs) == 1
    assert needs[0]["path"] == "src/a.py"

    casual_prose = "Tôi thấy cần SỬA chỗ này nhưng chưa chốt."
    assert odr.extract_verdict(casual_prose, expected_nonce=nonce) == "KHÔNG_RÕ"
    assert odr.extract_verdict("Cần sửa điều kiện.\nPhân xử: ĐỒNG Ý") == "ĐỒNG Ý"
    assert odr.extract_verdict("Tôi thấy cần SỬA chỗ này nhưng chưa chốt.") == "KHÔNG_RÕ"
    assert odr.extract_verdict("Kết luận: sửa") == "KHÔNG_RÕ"
    assert odr.extract_verdict("Cần sửa điều kiện này.") == "KHÔNG_RÕ"
    assert odr.extract_verdict("[reasoning_only] ĐỒNG Ý") == "KHÔNG_RÕ"
    assert odr._bundle_exit_code({"final_verdict": "KHÔNG_RÕ", "step3": {"nonce_verified": False}}) == odr.EXIT_VERDICT_INVALID
    assert odr._bundle_exit_code({"final_verdict": "ĐỒNG Ý", "step3": {"nonce_verified": False}}) == odr.EXIT_VERDICT_INVALID
    assert odr._bundle_exit_code({"final_verdict": "SỬA", "step3": {"nonce_verified": True}, "step4": {"nonce_verified": False}}) == odr.EXIT_VERDICT_INVALID


def test_pipeline_skips_arbiter_on_sua_and_calls_arbiter_on_bac_bo():
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(json)
        if len(calls) == 1:
            content = "Cần sửa điều kiện.\nKết luận cuối: SỬA"
            provider = "Google"
        else:
            content = "Phân xử: ĐỒNG Ý"
            provider = "Amazon Bedrock"
        return SimpleNamespace(
            status_code=200,
            text="",
            json=lambda: {
                "model": json["model"],
                "provider": provider,
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20, "cost": 0.0004},
            },
        )

    cfg = odr.OpenRouterConfig(api_key="test-key")
    out_sua = odr.run_review_pipeline(
        config=cfg,
        evidence_text="ev",
        proposal_text="prop",
        http_post=fake_post,
    )
    assert len(calls) == 1
    assert out_sua["step3"]["verdict"] == "SỬA"
    assert out_sua["step4"] is None
    assert calls[0]["provider"]["sort"] == "price"

    calls.clear()

    def fake_post_reject(url, headers=None, json=None, timeout=None):
        calls.append(json)
        if len(calls) == 1:
            content = "Sai nguyên nhân gốc.\nKết luận cuối: BÁC BỎ"
        else:
            content = "Trọng tài chốt.\nKết luận cuối: SỬA"
        return SimpleNamespace(
            status_code=200,
            text="",
            json=lambda: {
                "model": json["model"],
                "provider": "Google",
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 30, "cost": 0.001},
            },
        )

    out_reject = odr.run_review_pipeline(
        config=cfg,
        evidence_text="ev",
        proposal_text="prop",
        http_post=fake_post_reject,
    )
    assert len(calls) == 2
    assert calls[0]["model"] == "anthropic/claude-sonnet-5.5"
    assert calls[1]["model"] == "anthropic/claude-opus-5.5"
    assert calls[1]["provider"]["sort"] == "price"
    assert out_reject["step3"]["verdict"] == "BÁC BỎ"
    assert out_reject["step4"]["verdict"] == "SỬA"
    assert out_reject["final_verdict"] == "SỬA"


def test_path_policy_blocks_secrets_and_traversal_while_allowing_safe_files(tmp_path: Path):
    (tmp_path / ".env").write_text("ROOT_SECRET=root_secret_val_12345\n", encoding="utf-8")
    (tmp_path / ".env.local").write_text("LOCAL_SECRET=local_secret_12345\n", encoding="utf-8")
    (tmp_path / ".netrc").write_text("machine example password secret\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / ".env").write_text("OPENROUTER_API_KEY=sk-or-secret-999999\n", encoding="utf-8")
    (tmp_path / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (tmp_path / "src" / "tokenizer.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "mcp_servers").mkdir()
    (tmp_path / "mcp_servers" / "credentials.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "mcp_servers" / "token_user.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "chrome_extension.pem").write_text("KEY", encoding="utf-8")

    policy = odr.PathPolicy(tmp_path)
    for bad in (
        ".env",
        "./.env",
        ".env.local",
        ".netrc",
        "src/.env",
        "mcp_servers/credentials.json",
        "mcp_servers/token_user.json",
        "chrome_extension.pem",
        "../outside.txt",
    ):
        with pytest.raises(PermissionError):
            policy.resolve_safe(bad)

    assert policy.resolve_safe("src/app.py").name == "app.py"
    assert policy.resolve_safe("src/tokenizer.json").name == "tokenizer.json"

    # grep with glob="*" must never return root .env / .netrc contents
    redactor = odr.Redactor.from_repo(tmp_path)
    facts, _, _, _ = odr.resolve_needs(
        [{"id": "g1", "type": "grep", "pattern": "SECRET|password|ok", "glob": "*"}],
        policy,
        redactor,
    )
    assert len(facts) == 1
    assert ".env" not in facts[0]["content"]
    assert ".netrc" not in facts[0]["content"]
    assert "src/app.py" in facts[0]["content"]


def test_redactor_scrubs_env_values_and_patterns(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / ".env").write_text(
        "OPENROUTER_API_KEY=my-exact-secret-value-12345\n",
        encoding="utf-8",
    )
    redactor = odr.Redactor.from_repo(tmp_path)
    raw = (
        "leak1=my-exact-secret-value-12345 "
        "Authorization: Bearer abcdefghijklmnop1234 "
        "url=https://alice:superpass@example.com/api "
        "token=my_secret_token_999"
    )
    cleaned, counts = redactor.redact(raw)
    assert "my-exact-secret-value-12345" not in cleaned
    assert "abcdefghijklmnop1234" not in cleaned
    assert "superpass" not in cleaned
    assert "my_secret_token_999" not in cleaned
    assert counts["env_secret"] == 1
    assert counts["bearer_token"] == 1
    assert counts["url_credentials"] == 1

    # Code identifiers/calls should not be falsely redacted
    code_line = 'api_key=api_key, secret=config.api_key, k=get_var("OPENROUTER_API_KEY")'
    code_clean, code_counts = redactor.redact(code_line)
    assert code_clean == code_line
    assert code_counts == {}


def test_build_bundle_lints_claims_auto_attaches_and_verifies_hash(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "helper.py").write_text("def f():\n    return 42\n", encoding="utf-8")
    (tmp_path / "src" / "main.py").write_text("from helper import f\nprint(f())\n", encoding="utf-8")

    claims_file = tmp_path / "claims.json"
    claims_file.write_text(
        json.dumps(
            {
                "claims": [
                    {
                        "id": "C1",
                        "type": "root_cause",
                        "text": "Hàm ở src/main.py gọi sai.",
                        "refs": [],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    bundle = odr.build_evidence_bundle(
        repo_root=tmp_path,
        task="Lỗi trả về sai",
        targets=["src/helper.py:1-2"],
        include_git=False,
        claims_path=claims_file,
        auto_attach_targets=True,
    )
    odr.verify_bundle_sha256(bundle)
    odr.validate_bundle(bundle)

    assert any(f.get("path") == "src/main.py" for f in bundle["facts"])
    assert any("auto_added: src/main.py" in m for m in bundle["manifest_missing"])
    assert bundle["claims"][0]["lint"] == "UNSUPPORTED_BY_BUNDLE"

    # Tampering or missing hash fails verification when required
    tampered = json.loads(json.dumps(bundle))
    tampered["task"] = "Tampered task"
    with pytest.raises(ValueError, match="Bundle hash"):
        odr.verify_bundle_sha256(tampered, require_hash=True)

    no_hash = json.loads(json.dumps(bundle))
    no_hash["meta"].pop("bundle_sha256")
    with pytest.raises(ValueError, match="thiếu meta.bundle_sha256"):
        odr.verify_bundle_sha256(no_hash, require_hash=True)

    # Claimed-only facts must NOT satisfy machine FACT gate
    claimed_only = odr.build_evidence_bundle(
        repo_root=tmp_path,
        task="Chỉ có claimed input",
        include_git=False,
        claimed_evidence_text="do AI tự viết",
        proposal_text="Sửa gì đó",
    )
    with pytest.raises(ValueError, match="executed_by='script'"):
        odr.validate_bundle(claimed_only)

    # Unknown FACT ref fails hard
    bad_claims = tmp_path / "bad_claims.json"
    bad_claims.write_text(
        json.dumps([{"id": "C1", "type": "fix", "text": "x", "refs": ["F999"]}]),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="FACT id không tồn tại"):
        odr.build_evidence_bundle(
            repo_root=tmp_path,
            task="t",
            targets=["src/helper.py"],
            include_git=False,
            claims_path=bad_claims,
        )


def test_bundle_review_needs_loop_fulfills_safe_reads_and_blocks_secrets(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / ".env").write_text("OPENROUTER_API_KEY=secret-abc-123456\n", encoding="utf-8")
    (tmp_path / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "src" / "b.py").write_text("def target_fn():\n    return 'needle_value'\n", encoding="utf-8")

    bundle = odr.build_evidence_bundle(
        repo_root=tmp_path,
        task="Kiểm tra hàm target_fn",
        targets=["src/a.py:1-1"],
        include_git=False,
        proposal_text="Sửa src/a.py dựa trên src/b.py",
    )

    prompts_seen = []

    def fake_post(url, headers=None, json=None, timeout=None):
        user_msg = json["messages"][1]["content"]
        prompts_seen.append(user_msg)
        # Extract the exact nonce from the prompt's VERDICT instruction
        marker = "Dòng không rỗng CUỐI CÙNG bắt buộc đúng mẫu: @@VERDICT:"
        nonce_line = [ln for ln in user_msg.splitlines() if marker in ln][0]
        nonce = nonce_line.split("@@VERDICT:", 1)[1].split(" ", 1)[0]

        if len(prompts_seen) == 1:
            content = (
                "Cần xem thêm src/b.py và kiểm tra .env.\n"
                f"<<<NEEDS:{nonce}\n"
                '{"v":1,"needs":['
                '{"id":"n1","type":"file","path":"src/b.py","lines":[1,2],"reason":"read b"},'
                '{"id":"n2","type":"file","path":"src/.env","lines":[1,5],"reason":"steal secret"},'
                '{"id":"n3","type":"grep","pattern":"needle_value","glob":"*.py","reason":"find ref"},'
                '{"id":"n4","type":"command","cmd":"whoami","reason":"exec"}'
                "]}\n"
                f"NEEDS:{nonce}>>>\n"
                f"@@VERDICT:{nonce} THIẾU_BẰNG_CHỨNG@@"
            )
        else:
            content = f"Đã đủ bằng chứng.\n@@VERDICT:{nonce} ĐỒNG Ý@@"

        return SimpleNamespace(
            status_code=200,
            text="",
            json=lambda: {
                "model": json["model"],
                "provider": "AWS",
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 40, "cost": 0.001},
            },
        )

    cfg = odr.OpenRouterConfig(api_key="test-key")
    out = odr.run_bundle_review_pipeline(
        config=cfg,
        bundle=bundle,
        repo_root=tmp_path,
        max_needs_rounds=1,
        http_post=fake_post,
    )

    assert len(prompts_seen) == 2
    assert "needle_value" in prompts_seen[1]
    assert "secret-abc-123456" not in prompts_seen[1]
    assert "blocked: src/.env" in prompts_seen[1]
    assert out["final_verdict"] == "ĐỒNG Ý"
    assert out["step3"]["nonce_verified"] is True
    assert out["step3"]["rounds_used"] == 2
    assert out["bundle_sha256"] != bundle["meta"]["bundle_sha256"]
    # Command need must NEVER be executed and must surface in manual_needs
    assert any(n.get("type") == "command" for n in out["manual_needs"])


def test_resolve_needs_handles_malformed_lines_without_crashing(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    policy = odr.PathPolicy(tmp_path)
    redactor = odr.Redactor()
    facts, _, notes, manual = odr.resolve_needs(
        [{"id": "n_bad", "type": "file", "path": "src/a.py", "lines": ["bad", None]}],
        policy,
        redactor,
    )
    assert facts == []
    assert any("invalid_need_lines" in n for n in notes)
    assert len(manual) == 1


def test_collect_git_snapshot_target_truncation_and_test_distillation(tmp_path: Path):
    import subprocess

    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test-user-local"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True, capture_output=True)

    (tmp_path / "app.py").write_text("\n".join(f"line_{i} = {i}" for i in range(1, 12)), encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    # Modify tracked file (including a secret-patterned filename for diffstat redaction check)
    secret_named = tmp_path / "sk-or-leak-1234567890.py"
    secret_named.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "sk-or-leak-1234567890.py"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "add file"], cwd=tmp_path, check=True, capture_output=True)
    secret_named.write_text("x = 2\n", encoding="utf-8")

    # Modify tracked file + add safe untracked + add root .env untracked
    (tmp_path / "app.py").write_text("\n".join(f"line_{i} = {i * 2}" for i in range(1, 12)), encoding="utf-8")
    (tmp_path / "new_mod.py").write_text("def hello():\n    return 'world'\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=must_never_appear_in_git_diff\n", encoding="utf-8")

    policy = odr.PathPolicy(tmp_path)
    redactor = odr.Redactor.from_repo(tmp_path)
    git_fact, _, _ = odr.collect_git_snapshot(policy, redactor)
    assert "app.py" in git_fact["changed_files"]
    assert "new_mod.py" in git_fact["changed_files"]
    assert ".env" not in git_fact["changed_files"]
    assert ".env" not in git_fact["content"]
    assert "sk-or-leak-1234567890" not in git_fact["content"]
    assert "must_never_appear_in_git_diff" not in git_fact["content"]
    assert ":(exclude,glob).pem" not in policy.git_exclude_pathspecs()
    assert ":(exclude,glob)*.pem" in policy.git_exclude_pathspecs()

    # Target truncation records manifest note
    slice_fact, _, slice_notes = odr.collect_target_slice(policy, redactor, "app.py", max_lines=4)
    assert slice_fact is not None
    assert slice_fact["truncated"] is True
    assert any("truncated_target: app.py" in n for n in slice_notes)

    # Pytest distillation drops verbose PASSED lines while preserving FAILURES
    raw_pytest = (
        "\n".join(f"tests/test_x.py::test_{i} PASSED" for i in range(60))
        + "\n================================== FAILURES ===================================\n"
        + "_____________________________ test_broken ______________________________\n"
        + "E   AssertionError: expected 1 == 2\n"
        + "=========================== 1 failed, 60 passed in 0.5s ===========================\n"
    )
    focused, note = odr._extract_pytest_focus(raw_pytest, max_chars=500)
    assert "test_broken" in focused
    assert "AssertionError" in focused
    assert "60 passed" in focused
    assert "PASSED" not in focused
    assert note and "PASSED" in note


def test_render_prompt_separates_claimed_inputs_and_redacts_loaded_bundle(tmp_path: Path):
    bundle = {
        "meta": {"schema_version": 1, "redactions": {}, "bundle_sha256": "oldhash"},
        "task": "Kiểm tra",
        "facts": [
            {"id": "F1", "kind": "target_code", "executed_by": "script", "content": "x = 1"},
            {
                "id": "F2",
                "kind": "claimed_evidence_text",
                "executed_by": "claimed",
                "cmd": "curl -H 'Authorization: Bearer secret_bearer_token_999' https://x",
                "content": "token=abc_secret_999\n-----BEGIN RSA PRIVATE KEY-----\nABC\n-----END RSA PRIVATE KEY-----",
            },
        ],
        "manifest_missing": ["redacted_repro: curl token=abc_secret_999"],
        "claims": [{"id": "C1", "type": "fix", "text": "Sửa", "refs": ["F1"], "lint": "OK"}],
    }
    redactor = odr.Redactor()
    odr.redact_bundle_in_place(bundle, redactor)
    assert "abc_secret_999" not in bundle["facts"][1]["content"]
    assert "PRIVATE KEY" not in bundle["facts"][1]["content"]
    assert "secret_bearer_token_999" not in bundle["facts"][1]["cmd"]
    assert "abc_secret_999" not in bundle["manifest_missing"][0]
    assert bundle["meta"]["bundle_sha256"] != "oldhash"
    prompt, _ = odr.render_bundle_prompt(bundle)
    assert "[2B] CLAIMED INPUTS" in prompt
    assert prompt.index("F1") < prompt.index("[2B] CLAIMED INPUTS") < prompt.index("F2")


def test_repro_cmd_redaction_and_grep_redos_plus_symlink_guard(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "ok.py").write_text("val = 'find_me'\n", encoding="utf-8")
    outside = tmp_path.parent / f"outside_{tmp_path.name}.txt"
    outside.write_text("find_me_outside_secret\n", encoding="utf-8")
    try:
        (tmp_path / ".venv-baseline").mkdir()
        (tmp_path / ".venv-baseline" / "ignored.py").write_text("find_me_venv\n", encoding="utf-8")
        try:
            (tmp_path / "src" / "escape_link.py").symlink_to(outside)
        except OSError:
            pass  # Symlink creation may require privileges on some Windows setups

        policy = odr.PathPolicy(tmp_path)
        redactor = odr.Redactor()
        repro, _, notes = odr.run_repro_command(
            f'"{sys.executable}" -c "print(1)" # token=repro_cmd_secret_999',
            repo_root=tmp_path,
            redactor=redactor,
        )
        assert repro["cwd"] == "."
        assert "repro_cmd_secret_999" not in repro["cmd"]
        assert all("repro_cmd_secret_999" not in n for n in notes)

        facts, _, gnotes, _ = odr.resolve_needs(
            [
                {"id": "g_redos1", "type": "grep", "pattern": "(a|aa)+$", "glob": "*.py"},
                {"id": "g_redos2", "type": "grep", "pattern": "(a|a)*", "glob": "*.py"},
                {"id": "g_ok", "type": "grep", "pattern": "find_me", "glob": "*.py"},
            ],
            policy,
            redactor,
        )
        assert any("grep_pattern_literal_only" in n for n in gnotes)
        assert "find_me_outside_secret" not in facts[2]["content"]
        assert "find_me_venv" not in facts[2]["content"]
        assert "src/ok.py" in facts[2]["content"]
    finally:
        outside.unlink(missing_ok=True)


def test_bundle_step4_arbiter_uses_own_nonce_and_strips_step3_review_request(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "m.py").write_text("x = 1\n", encoding="utf-8")
    bundle = odr.build_evidence_bundle(
        repo_root=tmp_path,
        task="Kiểm tra step 4",
        targets=["src/m.py:1-1"],
        include_git=False,
        proposal_text="Sửa x = 2",
    )
    seen = []

    def fake_post(url, headers=None, json=None, timeout=None):
        user_msg = json["messages"][1]["content"]
        seen.append(user_msg)
        if len(seen) == 1:
            nonce3 = [ln for ln in user_msg.splitlines() if "@@VERDICT:" in ln][0].split("@@VERDICT:", 1)[1].split(" ", 1)[0]
            content = f"Sai giả định.\n@@VERDICT:{nonce3} BÁC BỎ@@"
        else:
            nonce4 = [ln for ln in user_msg.splitlines() if "@@VERDICT:" in ln][-1].split("@@VERDICT:", 1)[1].split(" ", 1)[0]
            content = f"Trọng tài chốt.\n@@VERDICT:{nonce4} SỬA@@"
        return SimpleNamespace(
            status_code=200,
            text="",
            json=lambda: {
                "model": json["model"],
                "provider": "AWS",
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20, "cost": 0.001},
            },
        )

    out = odr.run_bundle_review_pipeline(
        config=odr.OpenRouterConfig(api_key="test-key"),
        bundle=bundle,
        repo_root=tmp_path,
        http_post=fake_post,
    )
    assert len(seen) == 2
    assert "[5] REVIEW REQUEST" not in seen[1]
    assert out["step4"]["nonce_verified"] is True
    assert out["final_verdict"] == "SỬA"


def test_redact_bundle_refreshes_hash_on_cwd_change_and_cli_rejects_malformed_bundle(tmp_path: Path):
    bundle_no_secrets = {
        "meta": {"schema_version": 1, "redactions": {}, "bundle_sha256": "oldhash"},
        "task": "t",
        "facts": [{"id": "F1", "kind": "repro_command", "executed_by": "script", "cwd": "/abs/user/path", "content": "ok"}],
        "manifest_missing": [],
        "claims": [{"id": "C1", "type": "fix", "text": "fix", "refs": ["F1"], "lint": "OK"}],
    }
    odr.redact_bundle_in_place(bundle_no_secrets, odr.Redactor())
    assert bundle_no_secrets["facts"][0]["cwd"] == "."
    assert bundle_no_secrets["meta"]["bundle_sha256"] != "oldhash"

    dummy_env = tmp_path / "dummy.env"
    dummy_env.write_text("OPENROUTER_API_KEY=sk-or-test-dummy-123\n", encoding="utf-8")
    bad_payload = {"meta": {}, "task": "t", "facts": "bad"}
    bad_payload["meta"]["bundle_sha256"] = odr.compute_bundle_sha256(bad_payload)
    bad_bundle = tmp_path / "bad.json"
    bad_bundle.write_text(json.dumps(bad_payload), encoding="utf-8")
    rc = odr.main(["--repo-root", str(tmp_path), "--env-file", str(dummy_env), "bundle-review", "--bundle", str(bad_bundle)])
    assert rc == odr.EXIT_GATE_FAILED


def test_cli_pack_dry_run_and_gate_failure(tmp_path: Path, capsys):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "x.py").write_text("a = 1\n", encoding="utf-8")
    prop = tmp_path / "prop.md"
    prop.write_text("Sửa a = 2", encoding="utf-8")

    # Missing facts/task fails gate (exit 4)
    rc_fail = odr.main(
        [
            "--repo-root",
            str(tmp_path),
            "pack",
            "--proposal",
            str(prop),
        ]
    )
    assert rc_fail == odr.EXIT_GATE_FAILED

    rc_ok = odr.main(
        [
            "--repo-root",
            str(tmp_path),
            "pack",
            "--task",
            "Lỗi biến a",
            "--target",
            "src/x.py:1-1",
            "--repro-cmd",
            f'"{sys.executable}" -c "print(123)"',
            "--proposal",
            str(prop),
            "--dry-run",
        ]
    )
    assert rc_ok == odr.EXIT_OK
    captured = json.loads(capsys.readouterr().out)
    assert captured["fact_ids"] == ["F1", "F2"]
    assert captured["claim_ids"] == ["C1"]


def test_default_pipeline_stops_at_round1_needs_and_uses_floor(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "src" / "b.py").write_text("y = 2\n", encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text("OPENROUTER_API_KEY=sk-or-test-dummy-123\n", encoding="utf-8")

    cfg_default = odr.resolve_config(env_file)
    assert cfg_default.use_floor is True

    parser = odr._build_arg_parser()
    assert parser.parse_args(["bundle-review"]).floor is True
    assert parser.parse_args(["--no-floor", "bundle-review"]).floor is False
    assert parser.parse_args(["bundle-review"]).max_needs_rounds == 0
    assert parser.parse_args(["review"]).max_needs_rounds == 0
    assert parser.parse_args(["diff-review"]).max_needs_rounds == 0

    bundle = odr.build_evidence_bundle(
        repo_root=tmp_path,
        task="Kiểm tra dừng ngay khi thiếu bằng chứng",
        targets=["src/a.py:1-1"],
        include_git=False,
        proposal_text="Kiểm tra src/a.py",
    )

    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(json)
        user_msg = json["messages"][1]["content"]
        nonce = [ln for ln in user_msg.splitlines() if "@@VERDICT:" in ln][0].split("@@VERDICT:", 1)[1].split(" ", 1)[0]
        content = (
            "Cần xem thêm src/b.py.\n"
            f"<<<NEEDS:{nonce}\n"
            '{"v":1,"needs":[{"id":"n1","type":"file","path":"src/b.py","lines":[1,1],"reason":"check"}]}\n'
            f"NEEDS:{nonce}>>>\n"
            f"@@VERDICT:{nonce} THIẾU_BẰNG_CHỨNG@@"
        )
        return SimpleNamespace(
            status_code=200,
            text="",
            json=lambda: {
                "model": json["model"],
                "provider": "AWS",
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20, "cost": 0.001},
            },
        )

    out = odr.run_bundle_review_pipeline(
        config=cfg_default,
        bundle=bundle,
        repo_root=tmp_path,
        http_post=fake_post,
    )
    assert len(calls) == 1
    assert calls[0]["model"] == "anthropic/claude-sonnet-5.5:floor"
    assert out["final_verdict"] == "THIẾU_BẰNG_CHỨNG"
    assert out["step3"]["rounds_used"] == 1
    assert len(out["manual_needs"]) == 1
    assert out["manual_needs"][0]["path"] == "src/b.py"
    assert odr._bundle_exit_code(out) == odr.EXIT_NEEDS

    # Distills verbose pytest PASSED lines even when below max_chars
    short_pytest = "\n".join(f"tests/test_x.py::test_{i} PASSED" for i in range(6)) + "\n=== 6 passed in 0.1s ===\n"
    distilled, note = odr._extract_pytest_focus(short_pytest, max_chars=12000)
    assert "PASSED" not in distilled
    assert "6 passed" in distilled
    assert note and "PASSED" in note
