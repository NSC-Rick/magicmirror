"""Minimal PDF rendering of an execution Run Report — zero deps.

Produces a valid multi-page PDF (Helvetica text lines) so the report
exports offline without pulling in a PDF library. Layout is plain:
title block, section headings, wrapped monospace-ish body text. It is a
*printable* engineering document, not a design artifact — the HTML view
remains the rich rendering.
"""

import textwrap
from datetime import datetime, timezone

from .execution_report import milestones

PAGE_W, PAGE_H = 612, 792        # US Letter, points
MARGIN = 54
LINE_H = 13
CHAR_W = 7.2                      # ~10pt Helvetica average advance
COLS = int((PAGE_W - 2 * MARGIN) / (CHAR_W * 10 / 10))  # ~85 chars


def _escape(text):
    return (str(text).replace("\\", "\\\\").replace("(", "\\(")
            .replace(")", "\\)").replace("\r", " "))


def _wrap(text, indent=0):
    lines = []
    for raw in str(text).splitlines() or [""]:
        w = textwrap.wrap(raw, width=COLS - indent) or [""]
        lines.extend(w)
    return lines


def _lines_for_report(rep):
    """Flatten the canonical record into printable text lines."""
    ex = rep.get("execution") or {}
    exp = ex.get("experience") or {}
    trig = ex.get("trigger") or {}
    lines = [
        ("H1", "Magic Mirror — Run Report"),
        ("H2", f"{ex.get('run_id')}  ·  {ex.get('type')}  ·  "
               f"{ex.get('outcome') or rep.get('status')}"),
        ("B", ""),
        ("KV", f"Execution id: {ex.get('id')}"),
        ("KV", f"Experience: {exp.get('name') or '—'} "
               f"({exp.get('id') or '—'}) v{exp.get('version', '—')}"),
        ("KV", f"Device: {ex.get('device_id')}   Simulated: "
               f"{ex.get('simulated')}"),
        ("KV", f"Trigger: {trig.get('kind')} / {trig.get('source')}"),
        ("KV", f"Started (UTC): {ex.get('started_at')}"),
        ("KV", f"Ended (UTC):   {ex.get('ended_at')}"),
        ("KV", f"Elapsed: {ex.get('elapsed_ms')} ms   "
               f"Termination: {ex.get('termination_reason') or '—'}"),
        ("KV", f"Definition hash: {ex.get('definition_hash')}"),
    ]
    prov = rep.get("provenance") or {}
    rt, st = prov.get("runtime") or {}, prov.get("studio") or {}
    lines += [
        ("KV", f"Runtime: {rt.get('name')} {rt.get('version')} "
               f"git={rt.get('git_commit')}"
               f"{' DIRTY' if rt.get('git_dirty') else ''}"),
        ("KV", f"Studio:  {st.get('name') or '—'} "
               f"{st.get('version') or ''} "
               f"git={st.get('git_commit') or '—'}"),
    ]

    tl = rep.get("timeline") or {}
    if tl.get("scenes"):
        lines.append(("H2", "Scene timeline"))
        for s in tl["scenes"]:
            lines.append(("B",
                f"  {s.get('entered_elapsed_ms')}ms  {s.get('scene_id')}"
                f" — {s.get('outcome') or 'open'}"
                f" ({s.get('actual_duration_s')}s) -> "
                f"{s.get('destination') or '—'} "
                f"[{s.get('reason') or ''}]"))
    if tl.get("cues"):
        lines.append(("H2", "Cue executions"))
        for c in tl["cues"]:
            lines.append(("B",
                f"  {c.get('cue_id')} {c.get('type')} — "
                f"{c.get('status')} attempts={c.get('attempts')} "
                f"policy={c.get('completion_policy') or '—'}"
                f"{(' — ' + str(c.get('reason'))) if c.get('reason') else ''}"))

    if rep.get("decisions"):
        lines.append(("H2", "Director decision trace"))
        for d in rep["decisions"]:
            lines.append(("B",
                f"  {d.get('elapsed_ms')}ms event={d.get('event')} "
                f"scene={d.get('scene_id')} -> "
                f"{d.get('selected') or 'no transition'}"))
            for c in (d.get("candidates") or [])[:6]:
                lines.append(("B",
                    f"      cand {c.get('to_scene')} "
                    f"event={c.get('event')} cond={c.get('condition_met')}"
                    f" -> {'selected' if c.get('selected') else 'rejected'}"))

    if rep.get("warnings"):
        lines.append(("H2", "Warnings / failures"))
        lines += [("B", f"  ! {w}") for w in rep["warnings"]]

    rec = rep.get("recording") or {}
    if rec.get("reference") or rep.get("observations"):
        lines.append(("H2", "Operator observations"))
        if rec.get("reference"):
            lines.append(("KV", f"Recording: {rec['reference']}"))
        for o in rep.get("observations") or []:
            lines.append(("B", f"  [{o.get('acceptance')}] "
                               f"{o.get('observed_behavior') or ''} "
                               f"{o.get('notes') or ''}"))

    lines.append(("H2", "Chronological milestones"))
    for m in milestones(rep)[:40]:
        lines.append(("B", f"  {m.get('elapsed_ms')}ms  {m.get('label')}"
                           f"{' — ' + m['detail'] if m.get('detail') else ''}"))
    tel = rep.get("telemetry") or {}
    lines.append(("B", ""))
    lines.append(("B", f"events={tel.get('events_total')} "
                       f"dropped={tel.get('events_dropped')} "
                       f"samples={tel.get('samples')} "
                       f"schema={rep.get('schema_version')}"))
    return lines


def report_pdf_bytes(rep):
    """Render the canonical record to PDF bytes."""
    lines = _lines_for_report(rep)
    per_page = int((PAGE_H - 2 * MARGIN) / LINE_H) - 2
    pages = [lines[i:i + per_page]
             for i in range(0, max(len(lines), 1), per_page)] or [[]]

    objects = []          # (body bytes) list; object 1 = catalog later
    page_ids, content_ids = [], []

    def add(body):
        objects.append(body)
        return len(objects)          # 1-based object id

    # font object (id assigned later via placeholder order)
    font_id = 1
    pages_id = 2
    next_id = 3

    content_parts = []
    for page in pages:
        ops = ["BT", "/F1 10 Tf", f"{MARGIN} {PAGE_H - MARGIN} Td",
               "14 TL"]
        first = True
        for kind, text in page:
            size = {"H1": 16, "H2": 12}.get(kind, 9.5)
            if first:
                ops.append(f"/F1 {size} Tf")
                first = False
            else:
                ops.append("T*")
                ops.append(f"/F1 {size} Tf")
            ops.append(f"({_escape(text)}) Tj")
        ops.append("ET")
        stream = "\n".join(ops).encode("latin-1", "replace")
        cid = next_id; next_id += 1
        pid = next_id; next_id += 1
        content_ids.append(cid)
        page_ids.append(pid)
        content_parts.append(
            (cid, b"<< /Length %d >>\nstream\n" % len(stream)
             + stream + b"\nendstream"))
        content_parts.append(
            (pid, f"<< /Type /Page /Parent {pages_id} 0 R "
                  f"/MediaBox [0 0 {PAGE_W} {PAGE_H}] "
                  f"/Resources << /Font << /F1 {font_id} 0 R >> >> "
                  f"/Contents {cid} 0 R >>".encode()))

    body = {}
    body[font_id] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    kids = " ".join(f"{p} 0 R" for p in page_ids)
    body[pages_id] = f"<< /Type /Pages /Kids [{kids}] " \
                     f"/Count {len(page_ids)} >>".encode()
    for oid, blob in content_parts:
        body[oid] = blob
    catalog_id = next_id
    body[catalog_id] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode()

    n = catalog_id
    out = [b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"]
    offsets = [0] * (n + 1)
    pos = len(out[0])
    for oid in range(1, n + 1):
        offsets[oid] = pos
        chunk = f"{oid} 0 obj\n".encode() + body[oid] + b"\nendobj\n"
        out.append(chunk)
        pos += len(chunk)
    xref_pos = pos
    xref = [f"xref\n0 {n + 1}\n".encode(),
            b"0000000000 65535 f \n"]
    for oid in range(1, n + 1):
        xref.append(f"{offsets[oid]:010d} 00000 n \n".encode())
    trailer = (f"trailer\n<< /Size {n + 1} /Root {catalog_id} 0 R >>\n"
               f"startxref\n{xref_pos}\n%%EOF\n").encode()
    return b"".join(out + xref + [trailer])


def pdf_filename(rep):
    ex = rep.get("execution") or {}
    rid = ex.get("run_id") or ex.get("id") or "report"
    return f"{rid}-run-report.pdf"
