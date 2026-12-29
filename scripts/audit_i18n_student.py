# -*- coding: utf-8 -*-
"""学生视角 i18n 审计:找出 t() 键缺少中文翻译的条目(学生看到的英文)。"""
import json
import re
import sys
from pathlib import Path

WEB = Path(r"D:/EDU/deeptutor-desktop/vendor/DeepTutor/web")

# 1) 收集源码里全部 t("key") / t('key') 的键
key_re = re.compile(r'\bt\(\s*(["\'`])([^"\'`]{1,200}?)\1')
used = {}
for pattern in ("app/**/*.tsx", "app/**/*.ts", "components/**/*.tsx",
                "features/**/*.tsx", "features/**/*.ts", "hooks/**/*.ts",
                "lib/**/*.ts"):
    for f in WEB.glob(pattern):
        if "dist" in f.parts or "node_modules" in f.parts:
            continue
        try:
            src = f.read_text(encoding="utf-8")
        except Exception:
            continue
        rel = str(f.relative_to(WEB))
        for m in key_re.finditer(src):
            key = m.group(2)
            if not key.strip() or "$" in key or "{{" in key:
                continue  # 模板/插值跳过
            used.setdefault(key, []).append(rel)

# 2) 载入 zh 语言包
zh = {}
for name in ("app.json", "common.json"):
    p = WEB / "locales" / "zh" / name
    if p.exists():
        zh.update(json.loads(p.read_text(encoding="utf-8")))

# 3) 分类:缺失中文翻译的键(渲染为英文)
missing = {k: v for k, v in used.items() if k not in zh}
present = {k: v for k, v in used.items() if k in zh}

print(f"t() 键总数: {len(used)}  zh 已覆盖: {len(present)}  缺失(学生看到英文): {len(missing)}")
print()
print("=== 缺失中文翻译的键(按使用文件数排序,前 60) ===")
for k, files in sorted(missing.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:60]:
    print(f"[{len(files)}处] {k}")
