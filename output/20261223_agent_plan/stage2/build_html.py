import html
import re
from pathlib import Path

BASE = Path(r"D:/work/Crossr-E-commerce/output/20261223_agent_plan")
SRC = BASE / "stage1/organized_draft.md"
OUT = BASE / "stage2/formatted-跨境电商Agent平台开发流程计划书.html"

STYLE = """
:root {
  --ff-body: "Microsoft YaHei", "SimSun", sans-serif;
  --ff-heading: "Microsoft YaHei", "SimHei", sans-serif;
  --fs-h1: 18pt;
  --fs-h2: 15pt;
  --fs-h3: 13pt;
  --fs-body: 12pt;
  --fs-small: 10.5pt;
  --fs-cover-title: 28pt;
  --fw-bold: 700;
  --fw-normal: 400;
  --lh-body: 1.6;
  --lh-heading: 1.3;
  --color-primary: #1565C0;
  --color-text: #212121;
  --color-muted: #616161;
  --color-border: #D0D7DE;
  --color-head-bg: #E8F0FA;
  --spacing-paragraph: 0.7em;
  --spacing-section: 1.6em;
  --spacing-block: 1.1em;
  --cell-padding: 5px;
  --text-indent: 2em;
  --margin-page: 2.2cm;
  --page-content-width: 16.6cm;
  --border-thin: 1px;
  --table-width: 100%;
  --cover-top: 5cm;
  --align-center: center;
  --align-left: left;
  --margin-auto: auto;
}
@page { margin: var(--margin-page); @bottom-center { content: counter(page); } }
@page cover { margin: var(--margin-page); @bottom-center { content: none; } }
section[role="cover"] { page: cover; }
body {
  max-width: var(--page-content-width);
  margin-left: var(--margin-auto);
  margin-right: var(--margin-auto);
  font-family: var(--ff-body);
  font-size: var(--fs-body);
  line-height: var(--lh-body);
  color: var(--color-text);
}
p {
  font-family: var(--ff-body);
  font-size: var(--fs-body);
  line-height: var(--lh-body);
  color: var(--color-text);
  text-align: var(--align-left);
  text-indent: var(--text-indent);
  margin-top: var(--spacing-paragraph);
  margin-bottom: var(--spacing-paragraph);
}
h1, h2, h3 {
  font-family: var(--ff-heading);
  font-weight: var(--fw-bold);
  color: var(--color-primary);
  text-align: var(--align-left);
  text-indent: 0;
  line-height: var(--lh-heading);
}
h1 { font-size: var(--fs-h1); margin-top: var(--spacing-section); margin-bottom: var(--spacing-paragraph); border-bottom: var(--border-thin) solid var(--color-primary); }
h2 { font-size: var(--fs-h2); margin-top: var(--spacing-block); margin-bottom: var(--spacing-paragraph); }
h3 { font-size: var(--fs-h3); margin-top: var(--spacing-paragraph); margin-bottom: var(--spacing-paragraph); }
table { width: var(--table-width); border-collapse: collapse; margin-top: var(--spacing-paragraph); margin-bottom: var(--spacing-paragraph); font-size: var(--fs-small); }
th, td { border: var(--border-thin) solid var(--color-border); padding: var(--cell-padding); text-align: var(--align-left); font-family: var(--ff-body); font-size: var(--fs-small); line-height: var(--lh-body); vertical-align: top; }
th { background-color: var(--color-head-bg); font-weight: var(--fw-bold); color: var(--color-text); }
ul, ol { list-style: none; margin-top: var(--spacing-paragraph); margin-bottom: var(--spacing-paragraph); }
li { font-family: var(--ff-body); font-size: var(--fs-body); line-height: var(--lh-body); color: var(--color-text); text-align: var(--align-left); text-indent: 0; }
.cover-title { font-family: var(--ff-heading); font-size: var(--fs-cover-title); font-weight: var(--fw-bold); color: var(--color-primary); text-align: var(--align-center); text-indent: 0; margin-top: var(--cover-top); }
.cover-subtitle, .cover-meta { font-family: var(--ff-body); font-size: var(--fs-body); color: var(--color-muted); text-align: var(--align-center); text-indent: 0; }
.toc-title { font-family: var(--ff-heading); font-size: var(--fs-h1); font-weight: var(--fw-bold); color: var(--color-primary); text-align: var(--align-center); text-indent: 0; }
.toc-list, .toc-list ol, .toc-list ul { list-style: none; }
.toc-list li { font-size: var(--fs-body); margin-top: var(--spacing-paragraph); }
.toc-list ol li { font-size: var(--fs-small); }
"""


def inline(text):
    text = html.escape(text, quote=False)
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
    return text


def main():
    lines = SRC.read_text(encoding="utf-8").splitlines()
    body = []
    toc = []
    h1_n = 0
    h2_n = 0
    i = 0
    doc_title = "跨境电商 Agent 平台开发流程计划书"

    while i < len(lines):
        line = lines[i].rstrip()
        if not line.strip():
            i += 1
            continue
        if line.startswith("# "):
            doc_title = line[2:].strip()
            i += 1
            continue
        if line.startswith("## "):
            h1_n += 1
            h2_n = 0
            title = line[3:].strip()
            sid = f"section-{h1_n}"
            body.append(f'<h1 id="{sid}">{inline(title)}</h1>')
            toc.append((1, sid, title))
            i += 1
            continue
        if line.startswith("### "):
            h2_n += 1
            title = line[4:].strip()
            sid = f"section-{h1_n}-{h2_n}"
            body.append(f'<h2 id="{sid}">{inline(title)}</h2>')
            toc.append((2, sid, title))
            i += 1
            continue
        if line.startswith("#### "):
            title = line[5:].strip()
            body.append(f'<h3>{inline(title)}</h3>')
            i += 1
            continue
        if line.startswith("|"):
            block = []
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                block.append(lines[i].strip())
                i += 1
            rows = []
            for r in block:
                cells = [c.strip() for c in r.strip().strip("|").split("|")]
                if all(re.fullmatch(r":?-{2,}:?", c) for c in cells):
                    continue
                rows.append(cells)
            if rows:
                header, data = rows[0], rows[1:]
                out = ["<table>", "<thead><tr>"]
                out += [f"<th>{inline(c)}</th>" for c in header]
                out.append("</tr></thead><tbody>")
                for r in data:
                    out.append("<tr>")
                    out += [f"<td>{inline(c)}</td>" for c in r]
                    out.append("</tr>")
                out.append("</tbody></table>")
                body.extend(out)
            continue
        if line.startswith("- ") or re.match(r"^\d+\.\s", line):
            items = []
            while i < len(lines) and (lines[i].lstrip().startswith("- ") or re.match(r"^\d+\.\s", lines[i].lstrip())):
                raw = lines[i].lstrip()
                text = re.sub(r"^(-\s|\d+\.\s)", "", raw).strip()
                items.append(text)
                i += 1
            short = [t for t in items if len(t) <= 40]
            if short:
                body.append("<ul>")
                for t in short:
                    body.append(f"<li>{inline(t)}</li>")
                body.append("</ul>")
            for t in items:
                if len(t) > 40:
                    m = re.match(r"^([^：:]{2,24})[：:]\s*(.+)$", t)
                    if m:
                        body.append(f"<p><strong>{inline(m.group(1))}：</strong>{inline(m.group(2))}</p>")
                    else:
                        body.append(f"<p>{inline(t)}</p>")
            continue
        # paragraph (join wrapped lines until blank or block start)
        para = [line.strip()]
        i += 1
        while i < len(lines):
            nxt = lines[i].strip()
            if not nxt or nxt.startswith(("#", "|", "- ")) or re.match(r"^\d+\.\s", nxt):
                break
            para.append(nxt)
            i += 1
        body.append(f"<p>{inline(' '.join(para))}</p>")

    toc_html = ['<nav class="doc-toc" aria-label="文档目录">', '<p class="toc-title">目录</p>', '<ol class="toc-list">']
    h1_open = False
    sub_open = False
    for level, sid, title in toc:
        if level == 1:
            if sub_open:
                toc_html.append("</ol>")
                sub_open = False
            if h1_open:
                toc_html.append("</li>")
            toc_html.append(f'<li><a href="#{sid}">{inline(title)}</a>')
            h1_open = True
        else:
            if not sub_open:
                toc_html.append("<ol>")
                sub_open = True
            toc_html.append(f'<li><a href="#{sid}">{inline(title)}</a></li>')
    if sub_open:
        toc_html.append("</ol>")
    if h1_open:
        toc_html.append("</li>")
    toc_html.append("</ol></nav>")

    cover = f"""<section role="cover">
<p class="cover-title">{html.escape(doc_title, quote=False)}</p>
<p class="cover-subtitle">红框 7 个 Agent 首期 · 决策冻结版</p>
<p class="cover-meta">依据：需求规格说明书 V1.2 / ERP 接口测试记录（只读） / ERP 接口契约补齐_9接口 / 电商项目指导（第1部分）</p>
<p class="cover-meta">冻结决策：确定性销量基线 · Streamlit · 26 接口实测补齐 · 不启用写侧</p>
<p class="cover-meta">编制日期：2026-12-23　|　决策冻结：2026-12-24</p>
</section>"""

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="docx-page-size" content="A4">
<title>{html.escape(doc_title, quote=False)}</title>
<style>{STYLE}</style>
</head>
<body>
{cover}
<section role="cover">
{''.join(toc_html)}
</section>
<section role="body" data-page-restart="1">
{''.join(body)}
</section>
</body>
</html>"""
    OUT.write_text(doc, encoding="utf-8")
    print("WROTE", OUT, "chars", len(doc), "h1", h1_n, "toc", len(toc))


if __name__ == "__main__":
    main()
