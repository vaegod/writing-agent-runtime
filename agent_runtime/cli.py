from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .service import AgentError, AgentService
from .offline_validation import validate_body


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Qwen short-story content agent")
    subparsers = parser.add_subparsers(dest="command", required=True)

    create = subparsers.add_parser("create", help="Create a new story run")
    create.add_argument("--premise", required=True)
    create.add_argument("--title-hint")
    create.add_argument("--genre-hint")
    create.add_argument("--target-chars", type=int)
    create.add_argument("--explore-topics", action="store_true")
    create.add_argument("--plan-file", type=Path, help="JSON containing existing title/lead/setting/outline")
    create.add_argument("--mode", choices=("simple", "advanced"), default="simple")
    create.add_argument("--chapters", type=int, default=3)

    for command in ("status", "advance", "cancel", "recover"):
        item = subparsers.add_parser(command)
        item.add_argument("run_id")
    subparsers.choices["advance"].add_argument("--feedback")
    subparsers.choices["advance"].add_argument("--prompt", help="Additional instruction for this phase.")
    subparsers.choices["advance"].add_argument("--step", action="store_true", help="Advance one internal substep instead of the visible stage")

    focused = subparsers.add_parser("edit", help="Propose a title/lead or setting edit without restarting planning")
    focused.add_argument("run_id")
    focused.add_argument("--target", choices=("package", "setting"), required=True)
    focused.add_argument("--instruction", required=True)

    chat = subparsers.add_parser("chat", help="Chat with the current phase")
    chat.add_argument("run_id")
    chat.add_argument("--message", required=True)

    apply_chat = subparsers.add_parser("apply-chat", help="Apply an adoptable chat result")
    apply_chat.add_argument("run_id")
    apply_chat.add_argument("--message-id", required=True)

    memory = subparsers.add_parser("memory", help="Search existing story materials")
    memory.add_argument("run_id")
    memory.add_argument("--query", required=True)
    memory.add_argument("--limit", type=int, default=6)

    memory_index = subparsers.add_parser("memory-index", help="Build or refresh the FAISS memory index")
    memory_index.add_argument("run_id")
    memory_index.add_argument("--force", action="store_true")

    format_body = subparsers.add_parser("format-body", help="Normalize a story body and preserve a backup")
    format_body.add_argument("run_id")

    offline = subparsers.add_parser("offline-check", help="Check a current run or text file without a model")
    offline.add_argument("run_id", nargs="?")
    offline.add_argument("--file", type=Path)
    offline.add_argument("--target-chars", type=int)
    offline.add_argument("--sections", type=int)

    approve = subparsers.add_parser("approve", help="Approve or revise a checkpoint")
    approve.add_argument("run_id")
    approve.add_argument("--checkpoint", choices=("outline", "final_submission"), required=True)
    approve.add_argument("--decision", choices=("approve", "revise"), required=True)
    approve.add_argument("--feedback")

    args = parser.parse_args(argv)
    service = AgentService()
    try:
        if args.command == "create":
            state = service.create_run(
                premise=args.premise,
                title_hint=args.title_hint,
                genre_hint=args.genre_hint,
                explore_topics=args.explore_topics,
                target_chars=args.target_chars,
                initial_plan=json.loads(args.plan_file.read_text(encoding="utf-8-sig")) if args.plan_file else None,
                workflow_mode=args.mode, chapter_count=args.chapters,
            )
        elif args.command == "status":
            state = service.get_state(args.run_id)
        elif args.command == "advance":
            operation = service.advance if args.step else service.advance_stage
            state = operation(args.run_id, args.feedback, args.prompt)
        elif args.command == "edit":
            result = service.request_targeted_edit(args.run_id, args.target, args.instruction)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        elif args.command == "approve":
            state = service.approve(
                args.run_id,
                checkpoint=args.checkpoint,
                decision=args.decision,
                feedback=args.feedback,
                auto_advance=args.checkpoint == "final_submission" and args.decision == "approve",
            )
        elif args.command == "chat":
            result = service.chat(args.run_id, args.message)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        elif args.command == "apply-chat":
            result = service.apply_chat_message(args.run_id, args.message_id)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        elif args.command == "memory":
            result = service.search_memory(args.run_id, args.query, args.limit)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        elif args.command == "memory-index":
            result = service.rebuild_memory(args.run_id, force=args.force)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        elif args.command == "format-body":
            result = service.format_body(args.run_id)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        elif args.command == "offline-check":
            if args.file and not args.run_id:
                result = validate_body(args.file.read_text(encoding="utf-8-sig"), target=args.target_chars,
                                       expected_sections=args.sections)
            elif args.run_id and not args.file:
                result = service.offline_check(args.run_id)
            else:
                raise AgentError("Supply either run_id or --file for offline-check")
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        elif args.command == "recover":
            state = service.recover_interrupted_run(args.run_id)
        else:
            state = service.cancel(args.run_id)
    except (AgentError, ValueError, OSError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(state.to_dict(), ensure_ascii=False, indent=2))
    return 0
