"""Headless port of the O@W Colab notebook judge: one agentic Anthropic call with MCP tools.

Records MCP tool calls and a derived ``steps.json`` that mirrors rubric stages for comparison
with the Bench DAG, even though the notebook itself is a single LLM loop.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import anthropic
from django.conf import settings

logger = logging.getLogger(__name__)

TURN_PATTERN = re.compile(r"(?m)^(Coach|User):[ \t]*")
ROLE_MAP = {"Coach": "assistant", "User": "user"}
MCP_SERVER_NAME = "OAW Career Pathways MCP"
DEFAULT_JUDGE_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "medium"
DEFAULT_MAX_CONTINUATIONS = 5

TRANSITION_SCHEMA = {
    "type": "object",
    "properties": {
        "recommended_title": {"type": "string"},
        "matched_occ_2010": {"type": ["string", "null"]},
        "source_input_occupation": {"type": ["string", "null"]},
        "rank_in_pathways": {"type": ["integer", "null"]},
        "pathways_list_size": {"type": ["integer", "null"]},
        "within_occupation_move": {"type": "boolean"},
        "status": {"type": "string", "enum": ["PASS", "FAIL", "N/A"]},
    },
    "required": [
        "recommended_title",
        "matched_occ_2010",
        "source_input_occupation",
        "rank_in_pathways",
        "pathways_list_size",
        "within_occupation_move",
        "status",
    ],
    "additionalProperties": False,
}

RESULT_SCHEMA = {
    "type": "object",
    "properties": {
        "user_input_occupations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "stated_job": {"type": "string"},
                    "matched_occ_2010": {"type": ["string", "null"]},
                },
                "required": ["stated_job", "matched_occ_2010"],
                "additionalProperties": False,
            },
        },
        "applicability": {"type": "string", "enum": ["APPLICABLE", "NOT APPLICABLE"]},
        "not_applicable_reason": {
            "anyOf": [
                {
                    "type": "string",
                    "enum": [
                        "No match",
                        "Outside US",
                        "Credentials",
                        "CEO & Legislators",
                        "Industry",
                        "First Job",
                    ],
                },
                {"type": "null"},
            ],
        },
        "niche": {"type": ["boolean", "null"]},
        "niche_preference": {"type": ["string", "null"]},
        "transitions": {"type": "array", "items": TRANSITION_SCHEMA},
        "pass_percentage": {"type": ["number", "null"]},
        "final_result": {"type": "string", "enum": ["PASS", "FAIL", "N/A"]},
    },
    "required": [
        "user_input_occupations",
        "applicability",
        "not_applicable_reason",
        "niche",
        "niche_preference",
        "transitions",
        "pass_percentage",
        "final_result",
    ],
    "additionalProperties": False,
}

DISPUTED_TRANSCRIPT_IDS = [
    "732d199a-8dee-42e9-bc44-9fce5b06ae14",
    "e717bbd4-858f-4bc2-8c68-62a0204c650d",
    "6f3e6c46-f4cc-4719-8e9f-2ba1c5f1a602",
    "eb93b1c6-4a22-4b04-a62d-356ddb6e43d3",
    "c33d455f-d8fb-4543-b5dc-adcf4effc1fa",
    "39e490d5-8e8e-4355-b193-12d340222fb1",
    "e9014c14-b62b-498b-bd3a-ed1ab739e65e",
    "8b65f5d1-eff9-4f9a-94bf-e5cd7bdc59e7",
    "80e6df77-bb5d-4c82-94ab-e85d4d914e6d",
]


def default_rubric_path() -> Path:
    return Path(settings.BASE_DIR) / "Data" / "Rubric.md"


def default_results_dir() -> Path:
    return Path(settings.BASE_DIR) / "Testing_Results"


def structure_conversation(text: str) -> list[dict[str, Any]]:
    parts = TURN_PATTERN.split(text)
    turns = []
    for i in range(1, len(parts), 2):
        turns.append({
            "turn": len(turns) + 1,
            "role": ROLE_MAP[parts[i]],
            "content": parts[i + 1].strip(),
        })
    return turns


def conversation_json(conversation_text: str) -> str:
    return json.dumps(structure_conversation(conversation_text), ensure_ascii=False, separators=(",", ":"))


def coach_user_transcript(transcript) -> str:
    """Render a CareerBench transcript as the notebook's Coach/User text."""
    lines = []
    for msg in transcript.messages.filter(is_error=False).order_by("sequence_number"):
        text = (msg.text_content or "").strip()
        if not text:
            continue
        if msg.type == "learner":
            lines.append(f"User: {text}")
        elif msg.type == "advisor":
            lines.append(f"Coach: {text}")
    return "\n\n".join(lines)


def block_to_dict(block: Any) -> dict[str, Any]:
    """JSON-serializable view of an Anthropic content block."""
    raw = getattr(block, "model_dump", None)
    if callable(raw):
        return raw(mode="json")
    data: dict[str, Any] = {"type": getattr(block, "type", type(block).__name__)}
    for name in ("text", "name", "id", "tool_use_id", "input", "thinking", "signature"):
        if hasattr(block, name):
            data[name] = getattr(block, name)
    if hasattr(block, "content"):
        content = block.content
        if isinstance(content, list):
            data["content"] = [getattr(c, "text", str(c)) for c in content]
        else:
            data["content"] = getattr(content, "text", str(content))
    if hasattr(block, "is_error"):
        data["is_error"] = block.is_error
    return data


def extract_mcp_calls(blocks: list[Any]) -> list[dict[str, Any]]:
    results = {b.tool_use_id: b for b in blocks if getattr(b, "type", None) == "mcp_tool_result"}
    calls = []
    for block in blocks:
        if getattr(block, "type", None) != "mcp_tool_use":
            continue
        res = results.get(block.id)
        res_text = ""
        if res is not None:
            content = res.content if isinstance(res.content, list) else [res.content]
            res_text = "\n".join(getattr(c, "text", str(c)) for c in content)
        calls.append({
            "tool": block.name,
            "input": block.input,
            "is_error": getattr(res, "is_error", None),
            "result": res_text,
        })
    return calls


def derive_steps(verdict: dict[str, Any] | None, mcp_calls: list[dict[str, Any]]) -> dict[str, Any]:
    lookups = [c for c in mcp_calls if c.get("tool") == "lookup_occupation"]
    pathways = [c for c in mcp_calls if c.get("tool") == "eval_recommended_pathways"]
    if verdict is None:
        return {
            "user_occupations": None,
            "lookups": lookups,
            "applicability": None,
            "reference_pathways": pathways,
            "score": None,
        }
    return {
        "user_occupations": verdict.get("user_input_occupations"),
        "lookups": lookups,
        "applicability": {
            "applicability": verdict.get("applicability"),
            "not_applicable_reason": verdict.get("not_applicable_reason"),
            "niche": verdict.get("niche"),
            "niche_preference": verdict.get("niche_preference"),
        },
        "reference_pathways": pathways,
        "score": {
            "transitions": verdict.get("transitions"),
            "pass_percentage": verdict.get("pass_percentage"),
            "final_result": verdict.get("final_result"),
        },
    }


@dataclass
class JudgeConfig:
    anthropic_api_key: str
    mcp_authorization_token: str
    mcp_url: str = "https://mcp.opportunityatwork.org/"
    judge_model: str = DEFAULT_JUDGE_MODEL
    effort: str = DEFAULT_EFFORT
    max_continuations: int = DEFAULT_MAX_CONTINUATIONS
    rubric_path: Path | None = None

    def __post_init__(self) -> None:
        if self.rubric_path is None:
            self.rubric_path = default_rubric_path()
        rubric = self.rubric_path.read_text(encoding="utf-8")
        if "{{structured_conversation_json}}" not in rubric:
            raise ValueError(f"{self.rubric_path} is missing {{{{structured_conversation_json}}}}")
        self.rubric = rubric
        self.rubric_sha = hashlib.sha256(rubric.encode()).hexdigest()[:10]
        self.rubric_prefix, self.rubric_suffix = rubric.split("{{structured_conversation_json}}")
        self.client = anthropic.Anthropic(api_key=self.anthropic_api_key, max_retries=4)
        self.cache_warm = threading.Event()

    def build_content(self, conversation_text: str) -> list[dict[str, Any]]:
        return [
            {"type": "text", "text": self.rubric_prefix, "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": conversation_json(conversation_text) + self.rubric_suffix},
        ]

    def call_judge(self, conversation_text: str) -> tuple[Any, list[Any], dict[str, int]]:
        messages = [{"role": "user", "content": self.build_content(conversation_text)}]
        all_blocks: list[Any] = []
        usage = dict.fromkeys(
            ["input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"],
            0,
        )
        response = None
        for _ in range(self.max_continuations + 1):
            with self.client.beta.messages.stream(
                model=self.judge_model,
                max_tokens=64000,
                thinking={"type": "adaptive"},
                output_config={
                    "effort": self.effort,
                    "format": {"type": "json_schema", "schema": RESULT_SCHEMA},
                },
                betas=["mcp-client-2025-11-20"],
                mcp_servers=[{
                    "type": "url",
                    "url": self.mcp_url,
                    "name": MCP_SERVER_NAME,
                    "authorization_token": self.mcp_authorization_token,
                }],
                tools=[{
                    "type": "mcp_toolset",
                    "mcp_server_name": MCP_SERVER_NAME,
                    "default_config": {"enabled": False},
                    "configs": {
                        "lookup_occupation": {"enabled": True},
                        "eval_recommended_pathways": {"enabled": True},
                    },
                }],
                messages=messages,
                cache_control={"type": "ephemeral"},
            ) as stream:
                next(iter(stream), None)
                self.cache_warm.set()
                response = stream.get_final_message()
            all_blocks.extend(response.content)
            for key in usage:
                usage[key] += getattr(response.usage, key) or 0
            if response.stop_reason != "pause_turn":
                return response, all_blocks, usage
            messages.append({"role": "assistant", "content": response.content})
        assert response is not None
        return response, all_blocks, usage


def write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def judge_and_record(
    config: JudgeConfig,
    conversation_id: str,
    conversation_text: str,
    conversation_dir: Path,
) -> dict[str, Any]:
    """Judge one conversation and write audit files under ``conversation_dir``."""
    conversation_dir.mkdir(parents=True, exist_ok=True)
    (conversation_dir / "input.txt").write_text(conversation_text, encoding="utf-8")
    base: dict[str, Any] = {"conversation_id": conversation_id}
    try:
        response, blocks, usage = config.call_judge(conversation_text)
    except anthropic.APIConnectionError as exc:
        result = {**base, "error": f"connection error: {exc}"}
        write_json(conversation_dir / "usage.json", result)
        return result
    except anthropic.RateLimitError as exc:
        result = {**base, "error": f"rate limited: {exc}"}
        write_json(conversation_dir / "usage.json", result)
        return result
    except anthropic.APIStatusError as exc:
        result = {**base, "error": f"API {exc.status_code}: {exc.message}"}
        write_json(conversation_dir / "usage.json", result)
        return result

    mcp_calls = extract_mcp_calls(blocks)
    usage_out = {
        **usage,
        "served_by_model": response.model,
        "stop_reason": response.stop_reason,
        "n_mcp_calls": len(mcp_calls),
    }
    write_json(conversation_dir / "usage.json", usage_out)
    write_json(conversation_dir / "mcp_calls.json", mcp_calls)
    with (conversation_dir / "blocks.jsonl").open("w", encoding="utf-8") as handle:
        for block in blocks:
            handle.write(json.dumps(block_to_dict(block), ensure_ascii=False) + "\n")

    if response.stop_reason in ("refusal", "max_tokens", "pause_turn"):
        result = {**base, **usage_out, "error": f"stop_reason={response.stop_reason}"}
        write_json(conversation_dir / "steps.json", derive_steps(None, mcp_calls))
        return result

    text_blocks = [b.text for b in response.content if getattr(b, "type", None) == "text"]
    try:
        verdict = json.loads(text_blocks[-1])
    except (IndexError, json.JSONDecodeError) as exc:
        result = {
            **base,
            **usage_out,
            "error": f"could not parse judge output: {exc}",
            "raw_output": "\n".join(text_blocks),
        }
        write_json(conversation_dir / "steps.json", derive_steps(None, mcp_calls))
        return result

    write_json(conversation_dir / "verdict.json", verdict)
    write_json(conversation_dir / "steps.json", derive_steps(verdict, mcp_calls))
    statuses = [t["status"] for t in verdict["transitions"]]
    return {
        **base,
        **usage_out,
        "applicability": verdict["applicability"],
        "not_applicable_reason": verdict["not_applicable_reason"],
        "niche": verdict["niche"],
        "niche_preference": verdict["niche_preference"],
        "input_occupations": "; ".join(
            f"{o['stated_job']} -> {o['matched_occ_2010']}" for o in verdict["user_input_occupations"]
        ),
        "n_recommended": len(statuses),
        "n_pass": statuses.count("PASS"),
        "n_fail": statuses.count("FAIL"),
        "n_na": statuses.count("N/A"),
        "pass_percentage": verdict["pass_percentage"],
        "final_result": verdict["final_result"],
        "transitions": json.dumps(verdict["transitions"]),
        "mcp_calls": json.dumps(mcp_calls),
        "error": None,
    }


def resolve_mcp_token() -> str:
    """Prefer a live CareerBench OAuth access token; fall back to OPPWORK_MCP_API_KEY."""
    import os

    from careerbench_runner.evals.tool_auth import access_token

    if "career_pathways" in settings.JUDGE_TOOL_SERVERS:
        token = access_token("career_pathways")
        if token:
            return token
    env_token = os.environ.get("OPPWORK_MCP_API_KEY", "").strip()
    if env_token:
        return env_token
    raise RuntimeError(
        "No O@W MCP token: bind career_pathways in JUDGE_TOOL_SERVERS or set OPPWORK_MCP_API_KEY"
    )


def run_batch(
    *,
    run_name: str,
    conversations: list[tuple[str, str]],
    out_dir: Path,
    max_workers: int = 1,
    rerun: bool = False,
    judge_model: str = DEFAULT_JUDGE_MODEL,
    effort: str = DEFAULT_EFFORT,
    rubric_path: Path | None = None,
) -> Path:
    """Judge ``conversations`` of ``(id, coach_user_text)`` and write Testing_Results/<run>/."""
    run_dir = out_dir / re.sub(r"[^\w.-]+", "_", run_name.strip())
    run_dir.mkdir(parents=True, exist_ok=True)
    inputs_dir = run_dir / "inputs"
    conversations_dir = run_dir / "conversations"
    inputs_dir.mkdir(exist_ok=True)
    conversations_dir.mkdir(exist_ok=True)

    anthropic_key = settings.ANTHROPIC_API_KEY
    if not anthropic_key:
        raise RuntimeError("ANTHROPIC_API_KEY is empty")
    config = JudgeConfig(
        anthropic_api_key=anthropic_key,
        mcp_authorization_token=resolve_mcp_token(),
        judge_model=judge_model,
        effort=effort,
        rubric_path=rubric_path or default_rubric_path(),
    )

    run_meta = {
        "run_name": run_name,
        "judge_model": judge_model,
        "effort": effort,
        "rubric_file": str(config.rubric_path),
        "rubric_sha": config.rubric_sha,
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "conversation_ids": [cid for cid, _ in conversations],
        "max_workers": max_workers,
    }
    write_json(run_dir / "run_meta.json", run_meta)
    (run_dir / "rubric.md").write_text(config.rubric, encoding="utf-8")

    pending: list[tuple[str, str]] = []
    for conversation_id, text in conversations:
        (inputs_dir / f"{conversation_id}.txt").write_text(text, encoding="utf-8")
        verdict_path = conversations_dir / conversation_id / "verdict.json"
        if verdict_path.exists() and not rerun:
            logger.info("skip %s (verdict exists)", conversation_id)
            continue
        pending.append((conversation_id, text))

    results: list[dict[str, Any]] = []
    # Reload successful prior results for the aggregate CSV.
    for conversation_id, _text in conversations:
        verdict_path = conversations_dir / conversation_id / "verdict.json"
        usage_path = conversations_dir / conversation_id / "usage.json"
        if conversation_id in {p[0] for p in pending}:
            continue
        if verdict_path.exists():
            verdict = json.loads(verdict_path.read_text())
            usage = json.loads(usage_path.read_text()) if usage_path.exists() else {}
            mcp_path = conversations_dir / conversation_id / "mcp_calls.json"
            mcp_calls = json.loads(mcp_path.read_text()) if mcp_path.exists() else []
            statuses = [t["status"] for t in verdict.get("transitions") or []]
            results.append({
                "conversation_id": conversation_id,
                **usage,
                "applicability": verdict.get("applicability"),
                "not_applicable_reason": verdict.get("not_applicable_reason"),
                "niche": verdict.get("niche"),
                "niche_preference": verdict.get("niche_preference"),
                "input_occupations": "; ".join(
                    f"{o['stated_job']} -> {o['matched_occ_2010']}"
                    for o in verdict.get("user_input_occupations") or []
                ),
                "final_result": verdict.get("final_result"),
                "pass_percentage": verdict.get("pass_percentage"),
                "n_recommended": len(statuses),
                "n_pass": statuses.count("PASS"),
                "n_fail": statuses.count("FAIL"),
                "n_na": statuses.count("N/A"),
                "transitions": json.dumps(verdict.get("transitions") or []),
                "mcp_calls": json.dumps(mcp_calls),
                "error": None,
            })

    def one(item: tuple[str, str]) -> dict[str, Any]:
        conversation_id, text = item
        logger.info("judging %s", conversation_id)
        return judge_and_record(config, conversation_id, text, conversations_dir / conversation_id)

    if max_workers <= 1:
        for item in pending:
            results.append(one(item))
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {pool.submit(one, item): item[0] for item in pending}
            for future in as_completed(futures):
                results.append(future.result())

    results_path = run_dir / "results.csv"
    _write_results_csv(results_path, results)
    return run_dir


def _write_results_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    import csv

    fieldnames = [
        "conversation_id",
        "applicability",
        "not_applicable_reason",
        "niche",
        "niche_preference",
        "input_occupations",
        "final_result",
        "pass_percentage",
        "n_recommended",
        "n_pass",
        "n_fail",
        "n_na",
        "transitions",
        "mcp_calls",
        "input_tokens",
        "output_tokens",
        "n_mcp_calls",
        "served_by_model",
        "stop_reason",
        "error",
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in sorted(rows, key=lambda r: str(r.get("conversation_id", ""))):
            writer.writerow(row)
