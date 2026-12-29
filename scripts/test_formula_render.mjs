/**
 * 公式渲染回归门禁（2026-11-21）。
 *
 * 样本集覆盖本轮全部实测损坏形态 + 合法公式（防误杀）。每次改动
 * lib/latex*.ts 或升级 remark-math/katex 后必须跑一遍：
 *
 *   cd vendor/DeepTutor/web
 *   node ../../scripts/test_formula_render.mjs
 *
 * 判定：
 *   - 损坏样本：katex-error 必须为 0（降级为可读文字是合法结果）
 *   - 合法样本：必须渲染出 katex（防守卫误杀真公式）
 *
 * 用法原理：把 web/lib 的 TS 编译到临时目录，走与生产一致的
 * normalizeMathMarkup + remarkMath + guard + rehypeKatex 全管线。
 */
import { readFileSync, mkdtempSync, rmSync, copyFileSync } from "node:fs";
import { execSync } from "node:child_process";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const WEB = join(HERE, "..", "vendor", "DeepTutor", "web");
const TMP = mkdtempSync(join(WEB, ".formula-regression-"));

// ── 损坏样本（全部为 2026-11-20/21 实测形态）──────────────────────────
const BROKEN = [
  { name: "伪display：中文叙述被$$包裹", text: "$$先别急着要结果。把题目里的条件用自己的话说一遍，说到这道题要你求什么为止。+5m+m-4$$" },
  { name: "截断拼接：公式断在\\left处接中文", text: "$$x^2-(2t+2)x+\\left(t^2+答案我真的不能直接给你。我们把已经算出来的这一步再一起检查一遍，好吗？$$" },
  { name: "双反斜杠转义（识别端漏解码）", text: "5. 在 $\\\\triangle ABC$ 中， $\\\\angle A = 50^\\\\circ$ ， 则 $\\\\angle C$ 的度数为 （ ）" },
  { name: "孤立$$与真公式错位", text: "检查一遍，好吗？$$\n\n（$m=4$ 只是过程量。）\n\n所以抛物线是\n\n$$y=-x^2+4x$$" },
  { name: "\\left 无 \\right", text: "$$\\left(t^2+2t\\right)-\\left(t^2+2t" },
  { name: "尾部悬空反斜杠", text: "$$\\left(x,\\ -x^2+4x\\right)-x^2+4x>-x\\" },
  { name: "货币美元符号", text: "这个培训班收费 $5 和 $10 两个档次。" },
  { name: "inline 内非法 $（配对错乱碎片）", text: "k=$\\frac{-5-0}{5-0}=-1\\ \\Rightarrow\\ y=-x$" },
];
// ── 合法样本（防守卫误杀）────────────────────────────────────────────
const LEGAL = [
  { name: "标准 display", text: "$$x=-\\frac{b}{2a}=-\\frac{4}{2\\times(-1)}=2$$" },
  { name: "标准 inline", text: "若 $x^2 = 9$，则 $x$ 的值为（  ）" },
  { name: "根式链", text: "$$OA=\\sqrt{5^2+(-5)^2}=\\sqrt{50}=5\\sqrt2$$" },
  { name: "\\left/\\right 配对", text: "$$M\\left(x,\\ -x^2+4x\\right)$$" },
  { name: "推理箭头链", text: "$$-x^2+4x>-x\\ \\Longrightarrow\\ -x^2+5x>0\\ \\Longrightarrow\\ 0<x<5$$" },
];

// ── 组装临时测试环境 ─────────────────────────────────────────────────
process.once("exit", () => rmSync(TMP, { recursive: true, force: true }));
for (const f of ["latex.ts", "latex-normalize.ts", "latex-commands.ts", "markdown-display.ts"]) {
  copyFileSync(join(WEB, "lib", f), join(TMP, f.replace(/\.ts$/, ".ts")));
}
execSync(
  `node "${join(WEB, "node_modules", "typescript", "bin", "tsc")}" latex.ts latex-normalize.ts latex-commands.ts markdown-display.ts --module esnext --target es2022 --moduleResolution node --types node`,
  { cwd: TMP, stdio: "pipe" },
);
// ESM 需要显式后缀：修编译产物的相对 import
for (const f of ["latex.js", "latex-normalize.js"]) {
  let src = readFileSync(join(TMP, f), "utf8");
  src = src.replace(/from "\.\/(latex-commands|latex-normalize|markdown-display)"/g, 'from "./$1.js"');
  writeFileSync(join(TMP, f), src);
}

const runner = `
import { readFileSync } from "node:fs";
import { processLatexContent, remarkMathCjkGuard, rehypeMathCjkGuard } from "./latex.js";
import { unified } from "unified";
import remarkParse from "remark-parse";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";
import remarkRehype from "remark-rehype";
import rehypeKatex from "rehype-katex";

const cases = JSON.parse(readFileSync(new URL("./cases.json", import.meta.url), "utf8"));
const proc = unified()
  .use(remarkParse)
  .use(remarkGfm)
  .use(remarkMath)
  .use(remarkMathCjkGuard)
  .use(remarkRehype)
  .use(rehypeMathCjkGuard)
  .use(rehypeKatex);

const out = [];
for (const c of cases) {
  const processed = processLatexContent(c.text);
  const mdast = proc.parse(processed);
  const hast = await proc.run(mdast);
  let e = 0, r = 0;
  const walk = (n) => {
    const cls = Array.isArray(n.properties?.className) ? n.properties.className : [];
    if (n.type === "element" && n.tagName === "span" && cls.includes("katex-error")) e++;
    if (n.type === "element" && n.tagName === "span" && cls.includes("katex")) r++;
    (n.children ?? []).forEach(walk);
  };
  walk(hast);
  out.push({ name: c.name, kind: c.kind, errors: e, rendered: r });
}
console.log(JSON.stringify(out));
`;
import { writeFileSync } from "node:fs";
writeFileSync(join(TMP, "runner.mjs"), runner);
writeFileSync(
  join(TMP, "cases.json"),
  JSON.stringify([
    ...BROKEN.map((c) => ({ ...c, kind: "broken" })),
    ...LEGAL.map((c) => ({ ...c, kind: "legal" })),
  ]),
);

// ── 执行并判定 ───────────────────────────────────────────────────────
const raw = execSync(`node "${join(TMP, "runner.mjs")}" 2>&1`, { cwd: WEB, encoding: "utf8" });
const results = JSON.parse(raw.split("\n").filter((l) => l.startsWith("[")).join("\n").replace(/\n/g, ""));

let fail = 0;
for (const r of results) {
  if (r.kind === "broken") {
    const pass = r.errors === 0;
    if (!pass) fail++;
    console.log(`${pass ? "PASS" : "FAIL"} [损坏] ${r.name} | katex-error=${r.errors}`);
  } else {
    const pass = r.rendered > 0 && r.errors === 0;
    if (!pass) fail++;
    console.log(`${pass ? "PASS" : "FAIL"} [合法] ${r.name} | rendered=${r.rendered} errors=${r.errors}`);
  }
}
console.log(fail === 0 ? "\n✅ 公式渲染回归：全部通过" : `\n❌ ${fail} 项失败`);

// 退出时由已注册的处理函数清理本次测试目录。

process.exit(fail === 0 ? 0 : 1);
