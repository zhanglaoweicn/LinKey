#!/usr/bin/env python3
"""LinkTutor 本轮差异化功能回归（2026-11-20）。

覆盖：
- 错题自定义标签
- 变式生成/批改 + 原题调度不变
- 智能组卷蓝图
- 徽章能力指标
- 本地资料架上传/读取/删除/非法文件
- 视频课件统计接口
- 跨会话错题去重（临时目录）
- 毕业规则/复习间隔
- 知识点归组
- 相机入口统一性（静态检查）
- 关键页面可访问

用法：
  python scripts/test_diff_features.py --base-url http://127.0.0.1:62418
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "vendor" / "DeepTutor"))

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        PASS.append(name)
        print(f"[PASS] {name}")
    else:
        FAIL.append(name)
        print(f"[FAIL] {name} {detail}")


def request(base: str, path: str, *, method: str = "GET", payload=None, raw: bytes | None = None):
    data = raw
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{base.rstrip('/')}{path}", data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=180) as resp:
        body = resp.read()
        ctype = resp.headers.get("content-type", "")
        if "application/json" in ctype:
            return resp.status, json.loads(body.decode("utf-8"))
        return resp.status, body


def test_tags(base: str) -> None:
    _, data = request(base, "/api/homework/mistakes?child_id=default")
    items = data.get("mistakes") or []
    if not items:
        check("标签接口", False, "没有错题可测")
        return
    mid = items[0]["id"]
    original = items[0].get("user_tags") or []
    _, res = request(
        base,
        f"/api/homework/mistakes/{mid}/tags",
        method="POST",
        payload={"tags": [" 函数 ", "函数", "易错", "x" * 50]},
    )
    tags = res.get("tags") or []
    check("标签保存", res.get("ok") is True and tags[:2] == ["函数", "易错"], str(res))
    check("标签去重/截断", len(tags) == 3 and all(len(t) <= 20 for t in tags), str(tags))
    _, listed = request(base, "/api/homework/mistakes?child_id=default")
    found = next((m for m in listed.get("mistakes", []) if m["id"] == mid), {})
    check("标签持久化", found.get("user_tags") == tags, str(found.get("user_tags")))
    _, bad = request(
        base,
        f"/api/homework/mistakes/{mid}/tags",
        method="POST",
        payload={"tags": "not-a-list"},
    )
    check("标签非法输入", bad.get("ok") is False, str(bad))
    request(base, f"/api/homework/mistakes/{mid}/tags", method="POST", payload={"tags": original})


def test_variants(base: str) -> None:
    _, data = request(base, "/api/homework/mistakes?child_id=default")
    items = [m for m in data.get("mistakes") or [] if m.get("subject") == "math"]
    if not items:
        check("变式接口", False, "没有数学错题")
        return
    target = items[0]
    mid = target["id"]
    before_streak = target.get("master_streak")
    before_status = target.get("status")
    _, res = request(
        base,
        f"/api/homework/mistakes/{mid}/variants",
        method="POST",
        payload={"count": 3},
    )
    variants = res.get("variants") or []
    check("变式生成", res.get("ok") is True and 1 <= len(variants) <= 3, str(res)[:200])
    if not variants:
        return
    check(
        "变式字段",
        all(v.get("text") and v.get("answer") and v.get("difficulty") in ("easier", "same", "harder") for v in variants),
        str(variants)[:200],
    )
    item = variants[0]
    _, good = request(
        base,
        "/api/homework/variant-grade",
        method="POST",
        payload={
            "question_text": item["text"],
            "child_answer": item["answer"],
            "correct_answer": item["answer"],
            "mistake_id": mid,
            "knowledge_point": (target.get("knowledge_points") or [""])[0],
            "subject": target.get("subject"),
            "grade_band": target.get("grade_band"),
        },
    )
    check("变式答对批改", good.get("ok") is True and good.get("correct") is True, str(good))
    _, bad = request(
        base,
        "/api/homework/variant-grade",
        method="POST",
        payload={
            "question_text": item["text"],
            "child_answer": "0",
            "correct_answer": item["answer"],
            "mistake_id": mid,
            "subject": target.get("subject"),
        },
    )
    check("变式答错批改", bad.get("ok") is True and bad.get("correct") is False, str(bad))
    _, missing = request(base, "/api/homework/variant-grade", method="POST", payload={})
    check("变式缺参校验", missing.get("ok") is False, str(missing))
    _, after_data = request(base, "/api/homework/mistakes?child_id=default")
    after = next((m for m in after_data.get("mistakes", []) if m["id"] == mid), {})
    check(
        "变式不影响原题调度",
        after.get("master_streak") == before_streak and after.get("status") == before_status,
        f"{before_streak}/{before_status} -> {after.get('master_streak')}/{after.get('status')}",
    )


def test_worksheet_plan(base: str) -> None:
    for mode in ("weak", "review", "mixed"):
        _, res = request(base, "/api/homework/worksheet/plan", method="POST", payload={"count": 6, "mode": mode})
        ids = res.get("mistake_ids") or []
        check(f"智能组卷 {mode}", res.get("ok") is True and len(ids) <= 6 and len(ids) == len(set(ids)), str(res)[:200])
    _, res = request(base, "/api/homework/worksheet/plan", method="POST", payload={"count": 999, "mode": "weak"})
    check("组卷题量上限", res.get("count", 0) <= 30, str(res.get("count")))
    _, empty = request(base, "/api/homework/worksheet/plan", method="POST", payload={"count": 6, "child_id": "no-such-child"})
    check("组卷空档案", empty.get("ok") is True and empty.get("count") == 0, str(empty))


def test_badges(base: str) -> None:
    _, res = request(base, "/api/badges")
    metrics = res.get("metrics") or {}
    check("徽章指标", res.get("ok") is True and "variant_total" in metrics and "variant_correct" in metrics, str(metrics))
    ids = {b.get("id") for b in res.get("badges") or []}
    check("变式徽章存在", {"variant_first", "variant_6"} <= ids, str(ids))


def test_materials(base: str) -> None:
    with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as fh:
        fh.write("LinkTutor material regression\n".encode())
        path = Path(fh.name)
    boundary = "----LinkTutorTest"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="regression.txt"\r\n'
        "Content-Type: text/plain\r\n\r\n"
        "LinkTutor material regression\n"
        f"\r\n--{boundary}--\r\n"
    ).encode()
    # urllib needs the multipart content type; use a dedicated request here.
    req = urllib.request.Request(
        f"{base}/api/materials/upload",
        data=body,
        method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        res = json.loads(resp.read().decode())
    check("资料上传", res.get("ok") is True and res.get("id"), str(res))
    mid = res.get("id")
    _, listed = request(base, "/api/materials")
    check("资料列表", any(item.get("id") == mid for item in listed.get("materials", [])), str(listed)[:200])
    if mid:
        status, raw = request(base, f"/api/materials/{mid}")
        check("资料打开", status == 200 and b"material regression" in raw, f"{status}")
        _, deleted = request(base, f"/api/materials/{mid}", method="DELETE")
        check("资料删除", deleted.get("ok") is True, str(deleted))
        _, after = request(base, "/api/materials")
        check("资料删除后列表", all(item.get("id") != mid for item in after.get("materials", [])))
    # 非法扩展名
    bad_body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="bad.exe"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
        "MZ\r\n"
        f"--{boundary}--\r\n"
    ).encode()
    req = urllib.request.Request(
        f"{base}/api/materials/upload",
        data=bad_body,
        method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        bad = json.loads(resp.read().decode())
    check("资料非法扩展名", bad.get("ok") is False, str(bad))
    # 目录穿越/非法 id
    try:
        status, _ = request(base, "/api/materials/..%2F..%2Fdata")
    except urllib.error.HTTPError as exc:
        status = exc.code
    check("资料非法 id", status in (400, 404, 422), str(status))
    path.unlink(missing_ok=True)


def test_video_stats(base: str) -> None:
    _, res = request(base, "/api/homework/video-lessons/stats")
    check(
        "视频统计接口",
        res.get("ok") is True and isinstance(res.get("total"), int) and "by_day" in res,
        str(res)[:200],
    )


def test_dedupe() -> None:
    from deeptutor.services.mistakes.confusion import ingest_confusion_event
    from deeptutor.services.mistakes.store import MistakeStore

    with tempfile.TemporaryDirectory() as tmp:
        store = MistakeStore(home=tmp)
        q = "计算：12×5-15。"
        a = ingest_confusion_event(store, question_text=q, reason="不会", child_id="t")
        b = ingest_confusion_event(store, question_text=q, reason="不会", child_id="t")
        items = store.list(child_id="t")
        check("跨会话同题去重", a.id == b.id and len(items) == 1, f"{a.id}/{b.id}/{len(items)}")
        ingest_confusion_event(store, question_text="完全不同的题目 3+4", reason="不会", child_id="t")
        check("不同题不合并", len(store.list(child_id="t")) == 2)


def test_scheduler_rules() -> None:
    from deeptutor.learning.models import KnowledgeType
    from deeptutor.learning.scheduler import SpacedRepetitionScheduler
    from deeptutor.services.mistakes.review import MASTER_STREAK, _INTERVAL_ANCHORS

    check("旧接口毕业连对次数=3", MASTER_STREAK == 3, str(MASTER_STREAK))
    check("掌握度间隔锚点=1/3/7/15", _INTERVAL_ANCHORS[:4] == (1, 3, 7, 15), str(_INTERVAL_ANCHORS))
    scheduler = SpacedRepetitionScheduler(interval_sequences={KnowledgeType.PROCEDURE: [1, 3, 7, 15]})
    check(
        "调度器复习间隔=1/3/7/15",
        scheduler.interval_sequences[KnowledgeType.PROCEDURE] == [1.0, 3.0, 7.0, 15.0],
        str(scheduler.interval_sequences[KnowledgeType.PROCEDURE]),
    )


def test_kp() -> None:
    from deeptutor.services.mistakes.knowledge_points import canonicalize

    check("知识点归组-一元二次", canonicalize("math", "方程 x^2-4x+3=0 的两根之和") == ["一元二次方程"])
    check("知识点归组-一次函数", canonicalize("math", "一次函数 y=2x-1 的图象不经过") == ["一次函数"])
    check("知识点归组-重力", canonicalize("physics", "质量2千克的物体受到的重力") == ["重力"])


def test_camera_unification() -> None:
    web = ROOT / "vendor" / "DeepTutor" / "web"
    pages = [
        web / "app" / "tutor" / "capture" / "page.tsx",
        web / "app" / "tutor" / "training" / "page.tsx",
        web / "app" / "tutor" / "courseware" / "page.tsx",
    ]
    for page in pages:
        text = page.read_text(encoding="utf-8")
        check(f"相机统一-{page.parent.name}", "openCameraStream" in text and "CameraDevicePicker" in text)
        check(f"相机无裸调-{page.parent.name}", "navigator.mediaDevices.getUserMedia" not in text)
    modal = (web / "components" / "camera" / "CameraCaptureModal.tsx").read_text(encoding="utf-8")
    check("拍题弹窗共享设备键", 'from "@/lib/camera"' in modal and "CAMERA_DEVICE_KEY" in modal)


def test_camera_crop_unification() -> None:
    """所有拍摄入口共用设备选择与裁切。"""
    web = ROOT / "vendor" / "DeepTutor" / "web"
    pages = {
        "capture": web / "app" / "tutor" / "capture" / "page.tsx",
        "training": web / "app" / "tutor" / "training" / "page.tsx",
        "courseware": web / "app" / "tutor" / "courseware" / "page.tsx",
    }
    for name, path in pages.items():
        text = path.read_text(encoding="utf-8")
        check(f"拍摄设备选择-{name}", "CameraDevicePicker" in text)
        check(f"拍摄裁切-{name}", "PhotoCropDialog" in text)
        check(f"拍摄统一取流-{name}", "openCameraStream" in text)
    crop_dialog = (web / "components" / "camera" / "PhotoCropDialog.tsx").read_text(encoding="utf-8")
    check(
        "裁切弹窗统一",
        "lt-dialog-backdrop" in crop_dialog and "ShotCropper" in crop_dialog and "使用框选区" in crop_dialog,
    )
    modal = (web / "components" / "camera" / "CameraCaptureModal.tsx").read_text(encoding="utf-8")
    check(
        "拍题弹窗统一设备选择",
        "CameraDevicePicker" in modal and "<select" not in modal and "ShotCropper" in modal,
    )
    check(
        "拍题结果直达画布",
        "原卷画布" in modal and "/tutor/canvas?sid=" in modal and "题目列表" in modal,
    )
    check(
        "图片附件进入读题",
        "initialImage" in modal and "上传试卷" in modal and "仅作为附件" in modal,
    )
    composer = (web / "components" / "chat" / "home" / "ChatComposer.tsx").read_text(encoding="utf-8")
    check(
        "聊天单图附件走识别",
        "setUploadedImage({ dataUrl, name: file.name })" in composer
        and "setCameraOpen(true)" in composer
        and "picked.length === 1 && classifyFile(picked[0]) === \"image\"" in composer and "await normalizeImageFile(file)" in composer,
    )
    courseware = pages["courseware"].read_text(encoding="utf-8")
    check(
        "课件拍照后强制框选",
        "setQCropSrc(shot)" in courseware and "setQCropSrc(dataUrl)" in courseware,
    )
    check(
        "课件用裁切图识别",
        "recognizeQuestion(next)" in courseware and "const next = cropped || qCropSrc" in courseware,
    )


def test_dialog_unification() -> None:
    """学生端弹窗统一：同一遮罩、无原生确认框、无上游人格/技能入口。"""
    web = ROOT / "vendor" / "DeepTutor" / "web"
    tutor_pages = list((web / "app" / "tutor").rglob("page.tsx"))
    modal_pages = [
        p for p in tutor_pages
        if "lt-dialog-backdrop" in p.read_text(encoding="utf-8")
    ]
    check(
        "弹窗统一遮蔽层",
        len(modal_pages) >= 7 and not any(
            "bg-[rgba(24,18,14" in p.read_text(encoding="utf-8")
            or "bg-[rgba(36,31,26" in p.read_text(encoding="utf-8")
            for p in tutor_pages
        ),
        f"{len(modal_pages)} pages",
    )
    native = [
        p for p in tutor_pages
        if "window.confirm" in p.read_text(encoding="utf-8")
        or "window.prompt" in p.read_text(encoding="utf-8")
    ]
    check("无原生确认框", not native, str([str(p.relative_to(web)) for p in native]))

    composer = (web / "components" / "chat" / "home" / "ChatComposer.tsx").read_text(encoding="utf-8")
    check(
        "聊天创建菜单隐藏",
        "onCreateTargetChange && !tutorMode" in composer and "!tutorMode && showCapabilityChip" in composer,
    )
    check(
        "聊天人格/记忆隐藏",
        '"persona", "memory"' in composer and "hiddenSpaceKeys" in composer,
    )
    workspace = (web / "features" / "chat" / "components" / "ChatWorkspace.tsx").read_text(encoding="utf-8")
    check(
        "起始建议与页面定制隐藏",
        "!hasMessages && !isTutor" in workspace and "{!isTutor ? <PageCustomizeButton" in workspace,
    )
    check(
        "活动面板人格/记忆隐藏",
        "hideSpaceKeys={isTutor ? [\"persona\", \"memory\"] : undefined}" in workspace,
    )



def test_pages(web: str) -> None:
    for path in ("/tutor/mistakes", "/tutor/materials", "/tutor/worksheet?plan=weak&count=6", "/tutor/report", "/tutor/badges", "/tutor/history"):
        try:
            status, body = request(web, path)
            check(f"页面可访问 {path}", status in (200, 307) and len(body) > 1000, str(status))
        except Exception as exc:  # noqa: BLE001
            check(f"页面可访问 {path}", False, str(exc))


def test_band_mismatch() -> None:
    """卷头学段识别 + 档案不匹配提示 + 迁移。"""
    router = (ROOT / "vendor" / "DeepTutor" / "deeptutor" / "api" / "routers" / "homework.py").read_text(encoding="utf-8")
    check(
        "卷头学段识别",
        "def _infer_paper_grade_band" in router
        and '"paper_grade_band": _detected_band' in router
        and "detected_grade_band" in router,
    )
    check(
        "试卷可迁档案",
        '/homework/session/{sid}/move' in router and 'sess["child_id"] = target' in router,
    )
    web = ROOT / "vendor" / "DeepTutor" / "web"
    dialog = (web / "components" / "tutor" / "GradeBandMismatchDialog.tsx").read_text(encoding="utf-8")
    check("学段提示弹窗", "这张卷子看起来是" in dialog and "仍然保存在" in dialog)
    camera = (web / "components" / "camera" / "CameraCaptureModal.tsx").read_text(encoding="utf-8")
    capture = (web / "app" / "tutor" / "capture" / "page.tsx").read_text(encoding="utf-8")
    check(
        "拍题/拍整页接入学段提示",
        "GradeBandMismatchDialog" in camera
        and "GradeBandMismatchDialog" in capture
        and "moveHomeworkSession" in camera
        and "moveHomeworkSession" in capture,
    )


def test_solve_diagram_policy() -> None:
    """对话解题：按题目类型/难度补静态图，而不是一律动画。"""
    root = ROOT / "vendor" / "DeepTutor" / "deeptutor" / "capabilities" / "solve"
    tools = (root / "tools.py").read_text(encoding="utf-8")
    check(
        "解题计划判断是否配图",
        'name="needs_diagram"' in tools and 'name="diagram_goal"' in tools,
    )
    check(
        "需要图时提示生成静态图",
        "This problem does not need a figure" in tools and "workspace_present" in tools,
    )
    zh = (root / "prompts" / "zh" / "system.md").read_text(encoding="utf-8")
    check("中文图解策略", "图解策略" in zh and "值得配图" in zh and "不必配图" in zh)
    en = (root / "prompts" / "en" / "system.md").read_text(encoding="utf-8")
    check("英文图解策略", "Diagram policy" in en and "Worth a figure" in en)


def test_canvas_first() -> None:
    """拍整页提供画布、列表和错题重看；问一道题的多题照片直接进入画布。"""
    web = ROOT / "vendor" / "DeepTutor" / "web"
    capture = (web / "app" / "tutor" / "capture" / "page.tsx").read_text(encoding="utf-8")
    check(
        "拍整页读完可选画布、列表或错题重看",
        all(token in capture for token in (
            "setResultOpen(true)", "/tutor/canvas?sid=", "/tutor/paper?sid=", "&review=1",
        )),
    )
    modal = (web / "components" / "camera" / "CameraCaptureModal.tsx").read_text(encoding="utf-8")
    check(
        "问一道题整页直进画布",
        "if (!box && sid && probs.length > 1 && !missingNumbers(probs).length && probs.every(p => bbox1000(p.bbox)))" in modal
        and "/tutor/canvas?sid=" in modal,
    )
    canvas = (web / "app" / "tutor" / "canvas" / "page.tsx").read_text(encoding="utf-8")
    check("画布内保留题目列表", "/tutor/paper?sid=" in canvas and "列表" in canvas)
    check("题目浮层卡放大", "cardW = Math.min(460" in canvas and "stageW - cardW" in canvas and "cardHasInlineOptions" in canvas)


def test_paper_title_bbox() -> None:
    """试卷抬头命名 + 题框横向完整。"""
    web = ROOT / "vendor" / "DeepTutor" / "web"
    modal = (web / "components" / "camera" / "CameraCaptureModal.tsx").read_text(encoding="utf-8")
    check(
        "用试卷抬头命名",
        "cleanPaperTitle(res.paper_title" in modal and "renameHomeworkSession(sid, title" in modal,
    )
    ocr = (ROOT / "vendor" / "DeepTutor" / "deeptutor" / "agents" / "homework_reader" / "ocr_bboxes.py").read_text(encoding="utf-8")
    check(
        "题框按栏宽补齐",
        "col_x0" in ocr and "col_x1" in ocr and "rights" in ocr,
    )
    router = (ROOT / "vendor" / "DeepTutor" / "deeptutor" / "api" / "routers" / "homework.py").read_text(encoding="utf-8")
    check("旧题框自动重算", 'bbox_revision' in router and 'page.get("bbox_revision") == 4' in router)
    check(
        "缺框按邻题补齐",
        "def _fill_missing_bboxes" in router
        and router.count("_fill_missing_bboxes(") >= 4,
    )


def test_history_browser() -> None:
    """改版后仍需能回看以前问过的题和讲解过程。"""
    web = ROOT / "vendor" / "DeepTutor" / "web"
    page = (web / "app" / "tutor" / "history" / "page.tsx").read_text(encoding="utf-8")
    check(
        "历史对话页",
        "listSessions" in page and "searchSessions" in page and "/tutor/chat/" in page,
    )
    shell = (web / "components" / "tutor" / "TutorShell.tsx").read_text(encoding="utf-8")
    check("历史对话入口", 'href: "/tutor/history"' in shell and 'label: "Chat history", icon: History' in shell)


def test_visualize_fast_model() -> None:
    """动画解题优先快模型，避免重推理拖慢画布出图。"""
    import runpy
    services = ROOT / "vendor/DeepTutor/deeptutor/services"
    pick = runpy.run_path(str(services / "model_selection/visual_turn.py"))["select_visual_model"]
    profile = "llm-profile-agentplan"
    active = {"profile_id": profile, "model_id": "normal"}
    fast = {"profile_id": profile, "model_id": "fast", "model": "deepseek-v4.1-flash"}
    check("动画解题快模型优先", pick({"active": active, "options": [fast]}) ==
          {"profile_id": profile, "model_id": "fast"})
    executor = (services / "session/turns/executor.py").read_text(encoding="utf8")
    check("只在未指定模型的动画回合应用，保留用户选择",
          'if not requested and capability_name in {"visualize", "math_animator"}' in executor
          and "activate_llm_selection(automatic)" in executor
          and "reset_active_llm_selection(llm_scope_token)" in executor
          and pick({"active": active, "options": []}) is None)


def test_parent_report_privacy() -> None:
    """家长报告只对家长可见：学生侧栏无入口，直达 URL 也回 PIN。"""
    web = ROOT / "vendor" / "DeepTutor" / "web"
    shell = (web / "components" / "tutor" / "TutorShell.tsx").read_text(encoding="utf-8")
    check(
        "学生侧栏无家长报告",
        'href="/tutor/report"' not in shell and 'aria-label="家长报告"' not in shell,
    )
    report = (web / "app" / "tutor" / "report" / "page.tsx").read_text(encoding="utf-8")
    check(
        "报告页家长身份门",
        'const role = useSessionRole()' in report and 'const allowed = role === "parent"' in report and 0 <= report.find("if (!allowed) return;") < report.find("apiFetch(apiUrl(")
        and 'router.replace("/tutor/parent")' in report,
    )
    parent = (web / "app" / "tutor" / "parent" / "page.tsx").read_text(encoding="utf-8")
    check("家长页报告入口", 'router.push("/tutor/report")' in parent and "查看本周报告" in parent)
    check("报告保留家长身份", 'pathname === "/tutor/report"' in shell)


def test_voice_wiring() -> None:
    """语音业务环节：聊天语音输入、回复朗读、选中朗读、失败兜底。"""
    web = ROOT / "vendor" / "DeepTutor" / "web"
    composer = (web / "components" / "chat" / "home" / "ChatComposer.tsx").read_text(encoding="utf-8")
    check("聊天语音输入", "useVoiceRecorder" in composer and "录制语音" not in composer)
    recorder = (web / "hooks" / "useVoiceRecorder.ts").read_text(encoding="utf-8")
    check("语音走 STT 接口", "/api/voice/stt" in recorder and "MediaRecorder" in recorder)
    messages = (web / "features" / "chat" / "messages" / "ChatMessageList.tsx").read_text(encoding="utf-8")
    check("回复朗读按钮", "PlayAudioButton" in messages)
    selection = (web / "features" / "chat" / "components" / "SelectionActions.tsx").read_text(encoding="utf-8")
    check("选中文字朗读", "PlayAudioButton" in selection and "selection" in selection)
    speech = (web / "components" / "voice" / "SpeechButton.tsx").read_text(encoding="utf-8")
    check(
        "TTS 接口与系统朗读兜底",
        "/api/voice/tts" in speech and "speechSynthesis" in speech and "speakWithBrowser" in speech,
    )


def test_formula_rendering() -> None:
    r"""公式渲染：用户气泡、答案/批注、家长页等不能漏掉 \(...\)。"""
    web = ROOT / "vendor" / "DeepTutor" / "web"
    message_list = (web / "features" / "chat" / "messages" / "ChatMessageList.tsx").read_text(encoding="utf-8")
    check(
        "用户气泡识别 \\(...\\)",
        "hasMarkdownMath(visibleContent)" in message_list and "RichInlineMarkdown content={visibleContent}" in message_list and 'msg.content.includes("$")' not in message_list,
    )
    checks = {
        "家长页待确认题": (web / "app" / "tutor" / "parent" / "page.tsx", "RichInlineMarkdown content={item.question_text}"),
        "错题正确答案": (web / "app" / "tutor" / "mistakes" / "page.tsx", "RichInlineMarkdown content={m.correct_answer}"),
        "练习卷选项": (web / "app" / "tutor" / "worksheet" / "page.tsx", "RichInlineMarkdown content={body}"),
        "原卷作答批注": (web / "app" / "tutor" / "paper" / "page.tsx", "RichInlineMarkdown content={p.answer_text}"),
    }
    for name, (path, needle) in checks.items():
        check(name, needle in path.read_text(encoding="utf-8"))
    session_title = (web / "lib" / "session-title.ts").read_text(encoding="utf-8")
    check(
        "会话标题公式转纯文本",
        "mathToPlainTitle" in session_title and "\\\\frac" in session_title and "\\\\times" in session_title,
    )
    composer_input = (web / "components" / "chat" / "home" / "ComposerInput.tsx").read_text(encoding="utf-8")
    check(
        "输入框公式预览",
        "mathFragments" in composer_input and "Formula preview" in composer_input,
    )
    check(
        "输入框排版视图",
        "showMathPreview" in composer_input
        and "RichMarkdownRenderer" in composer_input
        and "enableMath" in composer_input
        and "点击编辑原文" not in composer_input,
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:62418")
    ap.add_argument("--web-url", default="http://127.0.0.1:62419")
    args = ap.parse_args()
    base = args.base_url.rstrip("/")
    test_tags(base)
    test_variants(base)
    test_worksheet_plan(base)
    test_badges(base)
    test_materials(base)
    test_video_stats(base)
    test_dedupe()
    test_scheduler_rules()
    test_kp()
    test_camera_unification()
    test_camera_crop_unification()
    test_voice_wiring()
    test_parent_report_privacy()
    test_band_mismatch()
    test_solve_diagram_policy()
    test_canvas_first()
    test_paper_title_bbox()
    test_history_browser()
    test_visualize_fast_model()
    test_dialog_unification()
    test_formula_rendering()
    test_pages(args.web_url.rstrip("/"))
    print("\n===== 汇总 =====")
    print(f"通过 {len(PASS)} · 失败 {len(FAIL)}")
    if FAIL:
        print("失败项：")
        for item in FAIL:
            print(" -", item)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
