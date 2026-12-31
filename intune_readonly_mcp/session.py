import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Annotated, Any

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .config import RESULT_PREFIX, ROWS_MAX, Settings
from .graph import Graph
from .result_files import ResultFiles, cut_note, safe_name
from .sample_graph import SampleGraph
from .sign_in import EntraSignIn
from .tables import REPLY_CHARACTERS, ListOptions, choose_columns, count_pivot, fit_rows, hide_small, hide_small_facts, shape_rows, show_fact
from .tenant_graph import TenantGraph

Environment = Annotated[
    str | None, Field(description="Which configured environment (tenant) to use; needed only when there are several")
]
Options = Annotated[ListOptions, Field(description="Filter, shape and limit the rows")]
NO_OPTIONS = ListOptions()
ALL_ROWS = ListOptions(limit=ROWS_MAX)


@dataclass
class Result:
    source: str
    environment: str
    summary: str
    facts: dict[str, Any]
    total: int
    rows: list[dict[str, Any]]
    file: str | None = None
    notes: list[str] = field(default_factory=list)


class Session:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.files = ResultFiles(settings.output_folder)
        self.environments: dict[str, Graph] = {
            tenant.name: TenantGraph(tenant.name, EntraSignIn(tenant.client_id, tenant.tenant_id))
            for tenant in settings.tenants
        }
        if not self.environments:
            self.environments = {"Sample": SampleGraph()}

    def graphs(self, environment: str | None) -> list[Graph]:
        if not environment:
            return list(self.environments.values())
        for name, graph in self.environments.items():
            if name.casefold() == environment.casefold():
                return [graph]
        raise ToolError(f"There is no environment '{environment}'. Environments: {', '.join(self.environments)}.")

    def origin(self, file: str) -> tuple[str, str]:
        source, _, rest = re.split(r"[\\/]", file)[-1].removeprefix(RESULT_PREFIX).partition("_")
        label = rest.partition("_")[0]
        environment = next((name for name in self.environments if safe_name(name) == label), label.strip("-"))
        return (source, environment) if source in ("sample", "graph") else ("local file", "")

    def graph(self, environment: str | None) -> Graph:
        graphs = self.graphs(environment)
        if len(graphs) > 1:
            raise ToolError(f"Say which environment to use: {', '.join(self.environments)}.")
        return graphs[0]

    def result(
        self,
        graph: Graph | None,
        name: str,
        summary: str,
        rows: Iterable[dict],
        options: ListOptions = NO_OPTIONS,
        facts: dict[str, Any] | None = None,
        notes: Iterable[str] = (),
        enrich: Callable[[list[dict]], str] | None = None,
        origin: tuple[str, str] = ("local file", ""),
    ) -> Result:
        source, environment = (graph.source, graph.environment) if graph else origin
        unlike = []
        kept = shape_rows(rows, options, unlike)
        notes = [*notes, *unlike]
        if enrich and (note := enrich(kept)):
            notes.append(note)
        pivot = count_pivot(kept, options)
        kept = choose_columns(kept, options)
        shown = pivot if options.pivot_rows else kept
        file = None
        if kept and (options.save_file or options.pivot_rows or len(kept) > options.limit):
            tables = {"Data": kept, "Pivot": pivot} if pivot else {"Data": kept}
            parts = [source.removesuffix(" file"), environment, name.replace("_", "-"), options.file_label or ""]
            label = "_".join(safe_name(part) or "-" for part in parts)
            file = str(self.files.write(label, tables, options.format))
            if file.endswith(".xlsx"):
                notes += cut_note([kept])
            elif pivot:
                notes.append(f"The counts are in {self.files.write(f'{label}-Counts', {'Pivot': pivot}, 'csv')}.")
        under = 0 if source == "sample" else self.settings.hide_counts_under
        if under and (options.pivot_rows or not kept):
            if source == "graph":
                facts = {name: hide_small_facts(value, under) for name, value in (facts or {}).items()}
            counts = hide_small([row["count"] for row in pivot], under)
            if counts != [row["count"] for row in pivot]:
                shown = [{**row, "count": count} for row, count in zip(pivot, counts, strict=True)]
                notes.append(f"Counts under {under} are hidden for privacy. The file has the exact counts.")
        visible = fit_rows(shown[: options.limit], options.cell_length, REPLY_CHARACTERS)
        if len(visible) < len(shown):
            where = "The file has all of them; query_result_file can filter it." if file else "Use columns or save_file to see more."
            notes.append(f"Showing {len(visible)} of {len(shown)} rows. {where}")
        return Result(
            source=source,
            environment=environment,
            summary=show_fact(summary),
            facts=show_fact(facts or {}),
            total=len(shown),
            rows=visible,
            file=file,
            notes=show_fact(notes),
        )


def session(ctx: Context) -> Session:
    return ctx.request_context.lifespan_context
