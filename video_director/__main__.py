"""Composer CLI（V2 §68：composer create/render/validate 同一引擎多入口）。

用法：
    python -m video_director compose --script script.txt --videos dir/ --images dir/ \
        [--bgm bgm-ambient-001] [--sfx 13.4:whoosh] [--out project_id]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _collect_files(d: str, exts: tuple) -> list:
    p = Path(d)
    if p.is_file():
        return [str(p)]
    return sorted(str(x) for x in p.iterdir() if x.suffix.lower() in exts)


def _validate_migration_source_snapshot(project_id: str):
    """Verify the source-IR archive linked from film-migration.json.

    Returns (True, []) when a declared archive is intact, (None, []) when this
    is not a migrated project or has no archive metadata, and (False, issues)
    when the manifest/archive is malformed, missing, or has a bad digest.
    """
    import hashlib

    from video_director import film_document as fd

    root = fd._project_root(fd.validate_project_id(project_id)).resolve()
    manifest_candidate = (root / fd.MIGRATION_NAME).resolve()
    try:
        manifest_candidate.relative_to(root)
    except ValueError:
        return False, [{"code": "INVALID_MIGRATION_MANIFEST_PATH",
                        "message": "film-migration.json 的解析路径超出项目目录"}]
    if not manifest_candidate.is_file():
        return None, []
    try:
        manifest = json.loads(manifest_candidate.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return False, [{"code": "MIGRATION_MANIFEST_INVALID",
                        "message": f"迁移清单不可读取或不是合法 JSON：{exc}"}]
    if not isinstance(manifest, dict):
        return False, [{"code": "MIGRATION_MANIFEST_INVALID",
                        "message": "迁移清单必须是 JSON 对象"}]

    archive_relative = manifest.get("source_snapshot_path")
    expected_digest = manifest.get("source_snapshot_sha256")
    if archive_relative is None and expected_digest is None:
        return None, []
    if not isinstance(archive_relative, str) or not archive_relative.strip() or not isinstance(expected_digest, str):
        return False, [{"code": "SOURCE_SNAPSHOT_METADATA_INCOMPLETE",
                        "message": "迁移清单缺少有效的 source_snapshot_path 或 source_snapshot_sha256"}]
    relative = Path(archive_relative)
    if relative.is_absolute() or "\\" in archive_relative or any(part in {"", ".", ".."} for part in relative.parts):
        return False, [{"code": "INVALID_SOURCE_SNAPSHOT_PATH",
                        "message": "来源快照路径必须是项目目录内的相对路径"}]
    snapshot_candidate = (root / relative).resolve()
    try:
        snapshot_candidate.relative_to(root)
    except ValueError:
        return False, [{"code": "INVALID_SOURCE_SNAPSHOT_PATH",
                        "message": "来源快照路径超出项目目录"}]
    if not snapshot_candidate.is_file():
        return False, [{"code": "SOURCE_SNAPSHOT_MISSING",
                        "path": archive_relative,
                        "message": "迁移清单引用的来源快照文件不存在"}]
    try:
        snapshot_bytes = snapshot_candidate.read_bytes()
    except OSError as exc:
        return False, [{"code": "SOURCE_SNAPSHOT_UNREADABLE",
                        "path": archive_relative, "message": f"来源快照不可读取：{exc}"}]
    actual_digest = hashlib.sha256(snapshot_bytes).hexdigest()
    if actual_digest != expected_digest:
        return False, [{"code": "SOURCE_SNAPSHOT_DIGEST_MISMATCH",
                        "path": archive_relative,
                        "expected_sha256": expected_digest,
                        "actual_sha256": actual_digest,
                        "message": "来源快照 SHA-256 与迁移清单不一致"}]
    try:
        snapshot = json.loads(snapshot_bytes.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        return False, [{"code": "SOURCE_SNAPSHOT_INVALID_JSON",
                        "path": archive_relative, "message": f"来源快照不是有效 UTF-8 JSON：{exc}"}]
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("project"), dict):
        return False, [{"code": "SOURCE_SNAPSHOT_INVALID_SCHEMA",
                        "path": archive_relative,
                        "message": "来源快照不是带有 project 对象的 CompositionIR JSON"}]
    return True, []


def main(argv=None):
    ap = argparse.ArgumentParser("video_director", description="AI Video Director")
    sub = ap.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("doctor", help="环境自检：必需能力缺失则在生成前阻塞")
    d.add_argument("--json", action="store_true", help="输出 JSON（供 WebUI/Skill 消费）")

    c = sub.add_parser("compose", help="文案+素材 → final.mp4")
    c.add_argument("--script", required=True, help="文案 txt 文件")
    c.add_argument("--videos", default=None, help="视频目录/文件")
    c.add_argument("--images", default=None, help="图片目录/文件")
    c.add_argument("--project-id", default=None)
    c.add_argument("--width", type=int, default=None)
    c.add_argument("--height", type=int, default=None)
    c.add_argument("--fps", type=int, default=None)
    c.add_argument("--narration", default=None, help="旁白音频（跳过 TTS 时提供）")
    c.add_argument("--bgm", default=None, help="BGM asset_id（音频库）")
    c.add_argument("--sfx", action="append", default=[],
                   help="SFX 事件 start:asset_id 或 start:tag1,tag2")
    c.add_argument("--init-test-audio", action="store_true",
                   help="先生成自产测试音频库")
    c.add_argument("--json", action="store_true", help="stdout 只输出结果 JSON")

    auto = sub.add_parser("auto", help="全自动成片：文案+TTS+字幕+成片")
    auto.add_argument("--script", required=True, help="文案 txt/md 文件")
    auto.add_argument("--videos", default=None, help="视频目录/文件")
    auto.add_argument("--images", default=None, help="图片目录/文件")
    auto.add_argument("--project-id", default="auto-run")
    auto.add_argument("--voice", default="zh-CN-XiaoxiaoNeural")
    auto.add_argument("--voice-rate", default="+0%")
    auto.add_argument("--semantic", default=None,
                      help="素材语义标注 assets_semantic.json（按内容匹配画面）")
    auto.add_argument("--style", default=None,
                      help="风格描述（留空 AUTO 决定）")
    auto.add_argument("--width", type=int, default=None)
    auto.add_argument("--height", type=int, default=None)
    auto.add_argument("--fps", type=int, default=None)
    auto.add_argument("--bgm", default=None)
    auto_mode = auto.add_mutually_exclusive_group()
    auto_mode.add_argument("--confirm", action="store_true",
                           help="先预览分镜再渲染（规划完成暂停，输出分镜书 + 项目ID）")
    auto_mode.add_argument("--auto", action="store_true",
                           help="不确认，一键到底")
    auto.add_argument("--json", action="store_true")

    txt = sub.add_parser("text", help="纯文案模式：文案 → 文字卡+旁白+字幕 → 成片（无需素材）")
    txt.add_argument("--script", required=True, help="文案 txt/md 文件")
    txt.add_argument("--project-id", default="text-run")
    txt.add_argument("--voice", default="zh-CN-XiaoxiaoNeural")
    txt.add_argument("--voice-rate", default="+0%")
    txt.add_argument("--style", default=None, help="风格描述（留空 AUTO）")
    txt.add_argument("--width", type=int, default=None)
    txt.add_argument("--height", type=int, default=None)
    txt.add_argument("--fps", type=int, default=None)
    txt.add_argument("--json", action="store_true")

    resume = sub.add_parser(
        "resume",
        help="人工确认后从 RENDERING 继续渲染（配合 auto --confirm 使用）",
    )
    resume.add_argument("--project-id", required=True,
                        help="auto --confirm 生成的 project_id")
    resume.add_argument("--edits", default=None,
                        help="edits JSON 文件路径（改素材/删场景/调顺序），"
                             "省略则直接用原分镜书确认渲染")
    resume.add_argument("--json", action="store_true")

    caps = sub.add_parser("capabilities", help="能力清单与 preflight 报告")

    generation_jobs = sub.add_parser(
        "generation-jobs", help="核查与人工处理结果不确定的视频供应商提交"
    )
    generation_jobs_sub = generation_jobs.add_subparsers(
        dest="generation_jobs_cmd", required=True
    )
    jobs_list = generation_jobs_sub.add_parser("list", help="列出项目的视频生成任务")
    jobs_list.add_argument("--project-id", required=True)
    jobs_list.add_argument("--status", default=None)
    jobs_resolve = generation_jobs_sub.add_parser(
        "resolve", help="在供应商后台核对后解除一条不确定提交"
    )
    jobs_resolve.add_argument("--project-id", required=True)
    jobs_resolve.add_argument("--job-id", required=True)
    jobs_outcome = jobs_resolve.add_mutually_exclusive_group(required=True)
    jobs_outcome.add_argument(
        "--provider-task-id", default=None,
        help="仅当供应商后台确认任务存在时填写其真实 task ID；恢复轮询，不重新提交",
    )
    jobs_outcome.add_argument(
        "--confirm-no-provider-task", action="store_true",
        help="仅当已核对供应商后台并确认未创建任务时使用；解除阻断但不自动提交",
    )

    film = sub.add_parser("film", help="读取、验证、编辑、检查或导出权威 film.html 工程")
    film_sub = film.add_subparsers(dest="film_cmd", required=True)
    for command, help_text in (
        ("status", "显示 film.html revision、画幅、轨道和片段摘要"),
        ("validate", "验证 film.html 协议、媒体引用和源区间声明"),
        ("edit", "按指定 base revision 原子提交 JSON 编辑操作并记录历史"),
        ("diff", "将指定历史 revision 与当前 film.html 比较"),
        ("look", "生成真实浏览器画面接触表并反序验证确定性"),
        ("render", "把固定 revision 的 film.html 导出为 MP4"),
    ):
        command_parser = film_sub.add_parser(command, help=help_text)
        command_parser.add_argument("--project-id", required=True)
        if command == "edit":
            command_parser.add_argument("--base-revision", required=True,
                                        help="从 film status 读取的精确 revision；过期时拒绝写入")
            command_parser.add_argument("--ops-file", required=True,
                                        help="UTF-8 JSON 文件，顶层必须是操作对象数组")
        if command == "diff":
            command_parser.add_argument("--from-revision", default=None,
                                        help="历史 revision；省略时比较最近一次编辑前的版本")
        if command == "look":
            command_parser.add_argument("--revision", required=True,
                                        help="必须来自本次 film status 的 revision；过期时在预览前拒绝")
            command_parser.add_argument("--times", default=None,
                                        help="逗号分隔的秒数，例如 0,1.5,4")
        if command == "render":
            command_parser.add_argument("--expected-revision", required=True,
                                        help="必须来自本次 film status 的精确 revision；过期时在渲染前拒绝")
            command_parser.add_argument("--fps", type=int, default=None,
                                        help="覆盖 film.html 保存的帧率；省略则使用项目帧率")
    
    a = ap.parse_args(argv)

    if a.cmd == "generation-jobs":
        from video_director import generation_job_admin

        try:
            if a.generation_jobs_cmd == "list":
                jobs = generation_job_admin.list_video_jobs(a.project_id, a.status)
                print(json.dumps(jobs, ensure_ascii=False, indent=2))
                sys.exit(0)
            resolved = generation_job_admin.resolve_video_submission(
                a.project_id,
                a.job_id,
                provider_task_id=a.provider_task_id,
                confirm_no_provider_task=a.confirm_no_provider_task,
            )
            print(json.dumps(resolved, ensure_ascii=False, indent=2))
            sys.exit(0)
        except Exception as exc:
            print(json.dumps({
                "ok": False,
                "code": getattr(exc, "code", "GENERATION_JOB_COMMAND_FAILED"),
                "error": str(exc),
            }, ensure_ascii=False, indent=2), file=sys.stderr)
            sys.exit(2)

    if a.cmd == "film":
        from difflib import unified_diff
        from video_director import film_document as fd

        def emit(payload, exit_code=0):
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            sys.exit(exit_code)

        try:
            pid = fd.validate_project_id(a.project_id)
            state = (
                fd.read_project_film_for_validation(pid)
                if a.film_cmd == "validate"
                else fd.read_project_film(pid)
            )
            if a.film_cmd == "status":
                if not state.get("exists"):
                    emit({"ok": True, "exists": False, "project_id": pid,
                          "message": "尚未初始化 film.html"})
                doc = state["doc"]
                clips = [clip for track in doc["tracks"] for clip in track["clips"]]
                markers = list(doc.get("markers") or [])
                duration = max((fd.clip_end(clip) or 0.0 for clip in clips), default=0.0)
                emit({
                    "ok": True, "exists": True, "project_id": pid,
                    "revision": state["rev"], "stage": doc["stage"],
                    "track_count": len(doc["tracks"]), "clip_count": len(clips),
                    "duration": round(duration, 6), "markers": markers,
                    "tracks": [{"id": track["id"], "flags": sorted(track["attrs"].keys()),
                                "clip_ids": [clip["id"] for clip in track["clips"]]}
                               for track in doc["tracks"]],
                })

            if a.film_cmd == "edit":
                if not state.get("exists"):
                    emit({"ok": False, "code": "FILM_NOT_INITIALIZED",
                          "error": "当前项目尚未初始化 film.html。"}, 2)
                try:
                    operations = json.loads(Path(a.ops_file).read_text(encoding="utf-8"))
                except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                    emit({"ok": False, "code": "INVALID_OPERATIONS_FILE",
                          "error": "无法读取编辑操作 JSON；请提供 UTF-8、合法 JSON 文件。",
                          "detail": str(exc)[:500]}, 2)
                if (not isinstance(operations, list) or not operations
                        or len(operations) > fd.MAX_OPERATIONS
                        or any(not isinstance(operation, dict) for operation in operations)):
                    emit({"ok": False, "code": "INVALID_OPERATIONS",
                          "error": f"编辑操作必须是 1–{fd.MAX_OPERATIONS} 个 JSON 对象组成的数组。"}, 2)
                # External agents go through exactly the same document validator,
                # locking, operation history and revision guard as the Studio.
                # Never use the UI's best-effort rebase behavior for an agent write.
                result = fd.edit_project_film(
                    pid, a.base_revision, operations, require_base=True, source="cli"
                )
                emit({
                    "ok": True, "project_id": pid,
                    "base_revision": a.base_revision,
                    "revision": result["rev"],
                    "operation_count": len(result["ops"]),
                    "operations": result["ops"],
                    "source": result["source"],
                    "rebased": False,
                })

            if a.film_cmd == "validate":
                if not state.get("exists"):
                    emit({"ok": False, "code": "FILM_NOT_INITIALIZED",
                          "error": "当前项目尚未初始化 film.html。"}, 2)
                doc = state["doc"]
                from video_director.film_source_range_validation import (
                    collect_source_range_issues,
                )
                from video_director.film_unmatched_qc import build_unmatched_qc_issues

                # Reuse the shared #223 rules. Parser-only diagnostics are merged
                # by safe clip ID and contain attribute names, never source values.
                issues = build_unmatched_qc_issues(doc)
                parser_issue_map = {
                    item["clip_id"]: item
                    for item in state.get("unmatched_parser_issues", [])
                }
                matched_parser_issue_ids = set()
                for issue in issues:
                    parser_issue = parser_issue_map.get(issue.get("clip_id"))
                    if parser_issue is None:
                        continue
                    matched_parser_issue_ids.add(issue["clip_id"])
                    issue["code"] = "UNMATCHED_SLOT_INVALID"
                    issue["severity"] = "ERROR"
                    issue["invalid_fields"] = list(dict.fromkeys(
                        list(issue.get("invalid_fields") or [])
                        + parser_issue["invalid_fields"]
                    ))
                    for field in parser_issue.get("null_fields", []):
                        issue[field] = None
                if matched_parser_issue_ids != set(parser_issue_map):
                    raise fd.FilmError(
                        "INVALID_FILM",
                        "???????? malformed UNMATCHED ????????????????? QC ???",
                        422,
                    )
                source_snapshot_checked, snapshot_issues = _validate_migration_source_snapshot(pid)
                issues.extend(snapshot_issues)
                checked_assets = 0
                resolved_media = {}
                for track in doc["tracks"]:
                    for clip in track["clips"]:
                        # UNMATCHED is an explicit no-source timeline slot. It
                        # must be reported by QC, not misclassified as a missing
                        # media URL/path by the ordinary asset existence check.
                        if clip.get("tag") == "unmatched":
                            continue
                        src = str((clip.get("attrs") or {}).get("src") or "")
                        try:
                            asset_path = fd.media_path_for_src(pid, src)
                            checked_assets += 1
                            resolved_media[clip["id"]] = asset_path
                            if not asset_path.is_file():
                                issues.append({"code": "MISSING_ASSET", "clip": clip["id"],
                                               "src": src, "message": "素材文件不存在"})
                        except Exception as exc:
                            issues.append({"code": getattr(exc, "code", "INVALID_MEDIA_PATH"),
                                           "clip": clip["id"], "src": src, "message": str(exc)})
                source_range_issues, media_probed_count = collect_source_range_issues(
                    pid, doc, resolved_media,
                )
                issues.extend(source_range_issues)
                clips = [clip for track in doc["tracks"] for clip in track["clips"]]
                duration = max((fd.clip_end(clip) or 0.0 for clip in clips), default=0.0)
                payload = {
                    "ok": not issues, "project_id": pid, "revision": state["rev"],
                    "stage": doc["stage"], "track_count": len(doc["tracks"]),
                    "clip_count": len(clips), "duration": round(duration, 6),
                    "assets_checked": checked_assets,
                    "media_probed_count": media_probed_count,
                    "source_snapshot_checked": source_snapshot_checked,
                    "issues": issues,
                    "note": "素材存在性、video/audio 源区间（真实媒体时长）和迁移来源快照摘要会在此检查；frame(t) 页面能力与实际逐帧确定性仍由 film look / film render 的真实浏览器验收。",
                }
                emit(payload, 0 if not issues else 1)

            if a.film_cmd == "diff":
                import json as _json
                from pathlib import Path as _Path
                history_path = fd.config.project_dir(pid) / fd.HISTORY_NAME
                if not state.get("exists"):
                    emit({"ok": False, "code": "FILM_NOT_INITIALIZED",
                          "error": "当前项目尚未初始化 film.html。"}, 2)
                if history_path.is_file():
                    history = _json.loads(history_path.read_text(encoding="utf-8"))
                else:
                    history = {"past": [], "future": []}
                entries = list(history.get("past", [])) + list(history.get("future", []))
                requested = getattr(a, "from_revision", None)
                candidate = None
                if requested is None and history.get("past"):
                    candidate = (history["past"][-1].get("before_rev"),
                                 history["past"][-1].get("before"))
                else:
                    for entry in entries:
                        if entry.get("before_rev") == requested:
                            candidate = (entry.get("before_rev"), entry.get("before"))
                            break
                        if entry.get("after_rev") == requested:
                            candidate = (entry.get("after_rev"), entry.get("after"))
                            break
                if not candidate or not isinstance(candidate[1], str):
                    emit({"ok": False, "code": "REVISION_NOT_IN_HISTORY",
                          "error": "找不到指定 revision 的历史快照；历史窗口最多保留最近 200 次编辑。",
                          "current_revision": state["rev"]}, 2)
                old_rev, old_text = candidate
                diff = "".join(unified_diff(
                    old_text.splitlines(keepends=True), state["text"].splitlines(keepends=True),
                    fromfile="film.html@" + str(old_rev),
                    tofile="film.html@" + str(state["rev"]),
                ))
                print(diff if diff else "无差异。")
                sys.exit(0)

            if a.film_cmd == "look":
                from video_director import film_render as film_render_mod
                expected_revision = a.revision.strip()
                if not expected_revision:
                    emit({"ok": False, "code": "INVALID_REVISION",
                          "error": "--revision 必须是从 film status 获取的非空 revision。"}, 2)
                requested_times = None
                if a.times:
                    try:
                        requested_times = [float(part.strip()) for part in a.times.split(",") if part.strip()]
                    except ValueError:
                        emit({"ok": False, "code": "INVALID_LOOK_TIMES",
                              "error": "--times 必须是逗号分隔的秒数。"}, 2)
                result = film_render_mod.look_project_film(
                    pid, expected_revision=expected_revision, times=requested_times
                )
                emit(result)

            if a.film_cmd == "render":
                from video_director import film_render as film_render_mod
                if not state.get("exists"):
                    emit({"ok": False, "code": "FILM_NOT_INITIALIZED",
                          "error": "当前项目尚未初始化 film.html。"}, 2)
                expected_revision = a.expected_revision.strip()
                if not expected_revision:
                    emit({"ok": False, "code": "INVALID_REVISION",
                          "error": "--expected-revision 必须是从 film status 获取的非空 revision。"}, 2)
                result = film_render_mod.render_project_film(pid, expected_revision, fps=a.fps)
                emit(result)

        except SystemExit:
            raise
        except Exception as exc:
            emit({"ok": False, "code": getattr(exc, "code", "FILM_COMMAND_FAILED"),
                  "error": str(exc)}, 1)

    if a.cmd == "capabilities":
        from video_director import capabilities as caps_mod
        print(caps_mod.capability_report())
        sys.exit(0)

    if a.cmd == "doctor":
        from video_director import doctor
        results = doctor.run_doctor()
        if getattr(a, "json", False):
            import json as _json
            print(_json.dumps(
                [{"name": r.name, "status": r.status, "detail": r.detail} for r in results],
                ensure_ascii=False, indent=2,
            ))
        else:
            print(doctor.format_doctor_report(results))
        sys.exit(1 if doctor.has_blocking_failures(results) else 0)

    # Legacy composition pipelines must not write a project whose timeline
    # authority has already moved to film.html. The dedicated "film" CLI above
    # remains the only supported editing/rendering path for such projects.
    if a.cmd in ("compose", "auto", "text", "resume"):
        from video_director import tool_executor
        legacy_project_id = getattr(a, "project_id", None) or {
            "compose": "cli-run", "auto": "auto-run", "text": "text-run",
        }.get(a.cmd, "")
        if legacy_project_id:
            from video_director import config as vd_config
            # compose/auto/text may legitimately create a fresh project. Only
            # bypass the legacy-authority preflight when no project directory
            # exists at all; an existing but unreadable project remains UNKNOWN
            # and must fail closed. Resume always requires an existing project.
            is_new_project = (
                a.cmd in ("compose", "auto", "text")
                and not (vd_config.composer_storage_root() / legacy_project_id).exists()
            )
            rejection = None if is_new_project else tool_executor.film_authority_rejection(
                legacy_project_id, f"legacy.cli.{a.cmd}"
            )
            if rejection is not None:
                print(json.dumps(rejection, ensure_ascii=False, indent=2))
                sys.exit(2)

    from video_director import pipeline

    if getattr(a, "init_test_audio", False):
        from video_director import audio
        audio.generate_test_audio_library()

    script = Path(a.script).read_text(encoding="utf-8")
    videos = _collect_files(a.videos, (".mp4", ".mov", ".mkv", ".webm")) if a.videos else []
    images = _collect_files(a.images, (".jpg", ".jpeg", ".png", ".webp")) if a.images else []

    if a.cmd == "text":
        # 纯文案模式：先做能力级 preflight（script-only 需要 tts+renderer）
        from video_director import capabilities as caps_mod
        ok, blocked, _degraded = caps_mod.preflight(["tts", "renderer"])
        if not ok:
            print(f"[X] 能力缺失，无法进入纯文案模式: {', '.join(blocked)}", file=sys.stderr)
            sys.exit(1)
        from video_director import script_only
        result = script_only.compose_script_only(
            script=script,
            project_id=getattr(a, "project_id", "text-run"),
            voice=a.voice,
            style_intent=a.style if getattr(a, "style", None) else None,
            width=a.width,
            height=a.height,
            fps=a.fps,
        )
    elif a.cmd == "auto":
        result = pipeline.compose_auto(
            script=script,
            video_files=videos,
            image_files=images,
            project_id=getattr(a, "project_id", "auto-run"),
            voice=a.voice,
            voice_rate=a.voice_rate,
            auto_confirm=not a.confirm,
            manual_manifest=a.semantic if getattr(a, "semantic", None) else None,
            style_intent=a.style if getattr(a, "style", None) else None,
            bgm_asset_id=a.bgm if getattr(a, "bgm", None) else None,
            width=a.width,
            height=a.height,
            fps=a.fps,
        )
    else:
        sfx_plan = []
        for item in a.sfx:
            start_str, _, spec = item.partition(":")
            ev = {"start": float(start_str)}
            if "," in spec or spec in ("whoosh", "impact", "click"):
                ev["tags"] = spec.split(",")
            else:
                ev["asset_id"] = spec
            sfx_plan.append(ev)

        result = pipeline.compose_project(
            script=script,
            video_files=videos,
            image_files=images,
            project_id=a.project_id or "cli-run",
            narration_file=a.narration,
            bgm_asset_id=a.bgm,
            sfx_plan=sfx_plan or None,
            width=a.width,
            height=a.height,
            fps=a.fps,
        )
    payload = {
        "final": result.final_path,
        "project_dir": result.project_dir,
        "narration_duration": result.narration_duration,
        "qc": result.qc_report,
        "warnings": result.warnings,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2 if not a.json else None))


if __name__ == "__main__":
    main()
