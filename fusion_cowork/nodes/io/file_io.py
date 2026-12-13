"""IO nodes — file input/output operations."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict

from ...engine.node import (
    BaseNode,
    NodeCategory,
    NodeResult,
    NodeStatus,
    register_node,
)

logger = logging.getLogger(__name__)


@register_node
class FileInputNode(BaseNode):
    """File input node — read a file list or directory contents as workflow input."""

    name = "file_input"
    display_name = "文件输入"  # i18n: user-facing
    category = NodeCategory.IO
    description = "读取文件列表或目录内容作为工作流数据源"  # i18n: user-facing
    icon = "📂"
    default_label = "文件输入"  # i18n: user-facing

    inputs = [
        {"key": "path", "label": "路径", "type": "string", "optional": True},  # i18n: user-facing
    ]
    outputs = [
        {"key": "files", "label": "文件列表", "type": "list[file]"},  # i18n: user-facing
        {"key": "total_count", "label": "文件总数", "type": "integer"},  # i18n: user-facing
        {"key": "total_size", "label": "总大小", "type": "string"},  # i18n: user-facing
    ]

    def get_params_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "default": "~",
                    "description": "输入路径（文件或目录）",  # i18n: user-facing
                },  # i18n: user-facing
                "recursive": {"type": "boolean", "default": True, "description": "递归子目录"},  # i18n: user-facing
                "file_patterns": {
                    "type": "string",
                    "default": "*",
                    "description": "文件过滤模式，逗号分隔",  # i18n: user-facing
                },  # i18n: user-facing
                "max_files": {"type": "integer", "default": 5000, "description": "最大文件数"},  # i18n: user-facing
                "include_hidden": {"type": "boolean", "default": False},
                "sort_by": {
                    "type": "string",
                    "enum": ["name", "date", "size", "type", ""],
                    "default": "name",
                    "description": "排序方式",  # i18n: user-facing
                },
                "sort_order": {"type": "string", "enum": ["asc", "desc"], "default": "asc"},
            },
            "required": ["path"],
        }

    async def execute(self, inputs: Dict[str, Any]) -> NodeResult:
        params = self.config.params
        input_path = inputs.get("path", params.get("path", ""))

        if not input_path:
            return NodeResult(status=NodeStatus.FAILED, error="未指定输入路径")  # i18n: user-facing

        path = Path(input_path).expanduser()
        if not path.exists():
            return NodeResult(status=NodeStatus.FAILED, error=f"路径不存在: {input_path}")  # i18n: user-facing

        from ...security import get_scoped_folder_manager

        scope = get_scoped_folder_manager()
        if not scope.ensure_allowed(path):
            return NodeResult(
                status=NodeStatus.FAILED,
                error=f"沙箱拒绝越界读取: {path}",  # i18n: user-facing
                summary="授权文件夹外路径被拦截",  # i18n: user-facing
            )

        recursive = params.get("recursive", True)
        patterns = [p.strip() for p in params.get("file_patterns", "*").split(",") if p.strip()]
        max_files = params.get("max_files", 5000)
        include_hidden = params.get("include_hidden", False)
        sort_by = params.get("sort_by", "name")
        sort_order = params.get("sort_order", "asc")

        import fnmatch

        files = []

        if path.is_file():
            files = [str(path)]
        else:
            for root, dirs, filenames in os.walk(str(path)):
                if not include_hidden:
                    dirs[:] = [d for d in dirs if not d.startswith(".")]
                    filenames = [f for f in filenames if not f.startswith(".")]

                for name in filenames:
                    if not patterns or any(fnmatch.fnmatch(name, p) for p in patterns):
                        fpath = Path(root) / name
                        files.append(str(fpath))
                        if len(files) >= max_files:
                            break
                if not recursive:
                    break
                if len(files) >= max_files:
                    break

        # Sort
        # Sort
        reverse = sort_order == "desc"
        if sort_by == "name":
            files.sort(key=lambda f: Path(f).name.lower(), reverse=reverse)
        elif sort_by == "date":
            files.sort(key=lambda f: Path(f).stat().st_mtime, reverse=reverse)
        elif sort_by == "size":
            files.sort(key=lambda f: Path(f).stat().st_size, reverse=reverse)
        elif sort_by == "type":
            files.sort(key=lambda f: Path(f).suffix.lower(), reverse=reverse)

        total_size = sum(Path(f).stat().st_size for f in files if Path(f).is_file())

        return NodeResult(
            status=NodeStatus.SUCCESS,
            data={
                "files": files,
                "total_count": len(files),
                "total_size": self._format_size(total_size),
                "total_size_bytes": total_size,
                "source_path": str(path),
            },
            summary=f"读取 {len(files)} 个文件 ({self._format_size(total_size)})",  # i18n: user-facing
        )

    def _format_size(self, size_bytes: int) -> str:
        for unit in ["B", "KB", "MB", "GB"]:
            if size_bytes < 1024:
                return f"{size_bytes:.1f}{unit}"
            size_bytes /= 1024
        return f"{size_bytes:.1f}TB"


@register_node
class FileOutputNode(BaseNode):
    """File output node — write workflow results to a file."""

    name = "file_output"
    display_name = "文件输出"  # i18n: user-facing
    category = NodeCategory.IO
    description = "将工作流处理结果写入文件"  # i18n: user-facing
    icon = "💾"
    default_label = "文件输出"  # i18n: user-facing

    inputs = [
        {"key": "data", "label": "输出数据", "type": "any"},  # i18n: user-facing
        {"key": "output_path", "label": "输出路径", "type": "string", "optional": True},  # i18n: user-facing
    ]
    outputs = [
        {"key": "file_path", "label": "输出文件路径", "type": "string"},  # i18n: user-facing
    ]

    def get_params_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "output_path": {
                    "type": "string",
                    "default": "~/Desktop/Output",
                    "description": "输出目录",  # i18n: user-facing
                },  # i18n: user-facing
                "file_name": {
                    "type": "string",
                    "default": "report_{date}",
                    "description": "输出文件名（不含扩展名）",  # i18n: user-facing
                },  # i18n: user-facing
                "format": {"type": "string", "enum": ["json", "text", "markdown", "csv"], "default": "json"},
                "overwrite": {"type": "boolean", "default": False},
            },
        }

    async def execute(self, inputs: Dict[str, Any]) -> NodeResult:
        data = inputs.get("data", {})
        params = self.config.params

        explicit_path = inputs.get("output_path") or params.get("output_path")
        if explicit_path:
            output_path = explicit_path
        else:
            # issue #776: engine runs default the output dir to the per-run
            # workspace; outside an engine run keep the legacy Desktop default
            from ...engine.workspace import current_workspace

            ws = current_workspace()
            output_path = str(ws) if ws else "~/Desktop/Output"
        file_name = params.get("file_name", "report_{date}")
        fmt = params.get("format", "json")
        overwrite = params.get("overwrite", False)

        out_dir = Path(output_path).expanduser()

        from ...security import get_scoped_folder_manager

        scope = get_scoped_folder_manager()
        if not scope.ensure_allowed(out_dir):
            return NodeResult(
                status=NodeStatus.FAILED,
                error=f"沙箱拒绝越界写入: {out_dir}",  # i18n: user-facing
                summary="授权文件夹外路径被拦截",  # i18n: user-facing
            )

        out_dir.mkdir(parents=True, exist_ok=True)

        import time

        date_str = time.strftime("%Y%m%d_%H%M%S")
        actual_name = file_name.replace("{date}", date_str)

        ext_map = {"json": ".json", "text": ".txt", "markdown": ".md", "csv": ".csv"}
        ext = ext_map.get(fmt, ".json")

        out_path = out_dir / f"{actual_name}{ext}"
        if out_path.exists() and not overwrite:
            out_path = out_dir / f"{actual_name}_{int(time.time())}{ext}"

        if not scope.ensure_allowed(out_path):
            return NodeResult(
                status=NodeStatus.FAILED,
                error=f"沙箱拒绝越界写入: {out_path}",  # i18n: user-facing
                summary="授权文件夹外路径被拦截",  # i18n: user-facing
            )

        # issue #775: journal pre-write state so the run's file effects can be rolled back
        from ...engine.rollback import mark_created, snapshot_before

        snapshot_before(out_path, op="write")

        try:
            if fmt == "json":
                import json as j

                out_path.write_text(j.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            elif fmt == "markdown":
                content = self._to_markdown(data)
                out_path.write_text(content, encoding="utf-8")
            elif fmt == "csv":
                content = self._to_csv(data)
                out_path.write_text(content, encoding="utf-8")
            else:
                out_path.write_text(str(data), encoding="utf-8")

            # issue #775: attach the created-file hash for create-case rollback
            mark_created(out_path)

            return NodeResult(
                status=NodeStatus.SUCCESS,
                data={"file_path": str(out_path), "format": fmt, "size": out_path.stat().st_size},
                summary=f"已输出到 {out_path.name}",  # i18n: user-facing
            )
        except Exception as e:
            return NodeResult(
                status=NodeStatus.FAILED,
                error=f"写入失败: {e}",  # i18n: user-facing
                summary="写入失败",  # i18n: user-facing
            )

    def _to_markdown(self, data: Any) -> str:
        if isinstance(data, dict):
            lines = ["# 处理报告\n"]  # i18n: user-facing
            for k, v in data.items():
                lines.append(f"## {k}")
                if isinstance(v, (list, dict)):
                    lines.append(f"```json\n{json.dumps(v, ensure_ascii=False, indent=2)}\n```")
                else:
                    lines.append(str(v))
                lines.append("")
            return "\n".join(lines)
        if isinstance(data, list):
            lines = ["# 处理报告\n"]  # i18n: user-facing
            for i, item in enumerate(data):
                lines.append(f"## 条目 {i + 1}")  # i18n: user-facing
                lines.append(f"```json\n{json.dumps(item, ensure_ascii=False, indent=2)}\n```")
                lines.append("")
            return "\n".join(lines)
        return str(data)

    def _to_csv(self, data: Any) -> str:
        if isinstance(data, list) and data:
            import csv
            import io

            output = io.StringIO()
            if isinstance(data[0], dict):
                writer = csv.DictWriter(output, fieldnames=data[0].keys())
                writer.writeheader()
                writer.writerows(data)
            else:
                for item in data:
                    output.write(f"{item}\n")
            return output.getvalue()
        if isinstance(data, dict):
            return "\n".join(f"{k},{v}" for k, v in data.items())
        return str(data)
