from __future__ import annotations

import json
import uuid
from typing import Any

from pepsicode.execution.filesystem import FILES
from pepsicode.tooling import ToolDefinition, ToolResult
from pepsicode.tools._schema import obj_schema, prop, req_str
from pepsicode.workspace import resolve_tool_path


def _validate(input_data: dict) -> dict:
    path = req_str(input_data, "path")
    cells = input_data.get("cells")
    if not isinstance(cells, list):
        raise ValueError("cells must be a list")
    for i, cell in enumerate(cells):
        if not isinstance(cell, dict):
            raise ValueError(f"cells[{i}] must be an object")
        if "source" not in cell:
            raise ValueError(f"cells[{i}] must have a 'source' field")
        if cell.get("cell_type", "code") not in ("code", "markdown"):
            raise ValueError(f"cells[{i}] cell_type must be 'code' or 'markdown'")
    return {"path": path, "cells": cells}


def _cell_source(cell: dict) -> str:
    src = cell.get("source", "")
    return "".join(src) if isinstance(src, list) else src


def _run(input_data: dict, context) -> ToolResult:
    target = resolve_tool_path(context, input_data["path"], "write")
    snapshot = FILES.snapshot(context, target, for_edit=True)
    new_cells = input_data["cells"]
    existing_cells: list[dict] = []
    if target.exists():
        try:
            existing_cells = json.loads(snapshot.text).get("cells", [])
        except (json.JSONDecodeError, KeyError):
            pass
    notebook: dict[str, Any] = {
        "cells": [],
        "metadata": {
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python", "version": "3.11.0"},
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    seen_ids: set[str] = set()
    for nc in new_cells:
        cid, ctype = nc.get("id"), nc.get("cell_type", "code")
        source = "\n".join(nc["source"]) if isinstance(nc["source"], list) else nc["source"]
        encoded_src: str | list[str] = source.split("\n") if "\n" in source else source
        matched = next(
            (ec for ec in existing_cells if (cid and ec.get("id") == cid) or (not cid and _cell_source(ec) == source)),
            None,
        )
        if matched is not None:
            updated = {**matched, "cell_type": ctype, "source": encoded_src}
            updated.setdefault("outputs", [])
            updated.setdefault("execution_count", None)
            if cid:
                updated["id"] = cid
                seen_ids.add(cid)
            notebook["cells"].append(updated)
        else:
            notebook["cells"].append(
                {
                    "id": cid or str(uuid.uuid4())[:8],
                    "cell_type": ctype,
                    "source": encoded_src,
                    "metadata": {},
                    "outputs": [],
                    "execution_count": None,
                }
            )
    for ec in existing_cells:
        eid = ec.get("id")
        if (eid and eid not in seen_ids) or (not eid and not any(nc["source"] == _cell_source(ec) for nc in new_cells)):
            notebook["cells"].append(ec)
    FILES.write_text(
        context, target, json.dumps(notebook, indent=1, ensure_ascii=False) + "\n", expected=snapshot.version
    )
    cells = notebook["cells"]
    code_n = sum(c["cell_type"] == "code" for c in cells)
    md_n = sum(c["cell_type"] == "markdown" for c in cells)
    lines = [
        f"Notebook updated: {input_data['path']}",
        f"Total cells: {len(cells)}",
        f"  Code cells: {code_n}",
        f"  Markdown cells: {md_n}",
        "",
        "Cells:",
    ]
    for i, cell in enumerate(cells, 1):
        src = "\n".join(cell["source"]) if isinstance(cell["source"], list) else cell["source"]
        icon = "📝" if cell["cell_type"] == "code" else "📋"
        lines.append(f"  {icon} [{i}] {cell['cell_type']}: {src[:60].replace(chr(10), ' ')}...")
    return ToolResult(ok=True, output="\n".join(lines))


notebook_edit_tool = ToolDefinition(
    name="notebook_edit",
    description="Edit a Jupyter Notebook (.ipynb). Pass the complete list of cells to update. Each cell needs 'source' (string) and optionally 'cell_type' (code/markdown, default: code) and 'id' to match existing cells. Cells not matched will be added; existing cells not matched will be preserved.",
    input_schema=obj_schema(
        {
            "path": prop("string", "Path to the .ipynb file"),
            "cells": prop(
                "array",
                "Complete list of cells. Each cell: {source, cell_type?, id?}",
                items=obj_schema(
                    {
                        "id": prop("string", "Cell ID (to match existing)"),
                        "cell_type": prop("string", "Cell type (default: code)", enum=["code", "markdown"]),
                        "source": prop("string", "Cell content"),
                    },
                    ["source"],
                ),
            ),
        },
        ["path", "cells"],
    ),
    validator=_validate,
    run=_run,
)
