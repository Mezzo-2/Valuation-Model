import ast
import importlib.util
import subprocess
import sys
import unittest

from valuation.shared.io import PROJECT_ROOT


class ImportBoundaryTests(unittest.TestCase):
    def test_production_packages_follow_dependency_direction(self):
        root = PROJECT_ROOT / "valuation"
        errors = []
        for package in ("financial_data", "methods", "forecast", "research", "report", "shared", "comein"):
            for path in sorted((root / package).rglob("*.py")):
                module = ".".join(path.relative_to(PROJECT_ROOT).with_suffix("").parts)
                context = module.rpartition(".")[0]
                forbidden = {
                    "financial_data": ("valuation.methods", "valuation.forecast", "valuation.report"),
                    "methods": ("valuation.report",),
                    "forecast": ("valuation.report", "valuation.methods"),
                    "research": ("valuation.report",),
                    "report": (),
                    "shared": ("valuation.methods", "valuation.forecast", "valuation.research", "valuation.report"),
                    "comein": ("valuation.methods", "valuation.forecast", "valuation.research", "valuation.report"),
                }[package] + (
                    "valuation.pe", "valuation.pb", "valuation.workbook", "valuation.pipeline", "valuation.dcf",
                    "valuation.segment_split", "valuation.segment_research", "valuation.operating_cost",
                    "valuation.peer_valuation", "valuation.historical_financials", "valuation.research_dossier",
                )
                if not module.startswith("valuation.research.segment_split."):
                    forbidden += ("valuation.research.segment_split.collect", "valuation.research.segment_split.split_agent")
                if module.startswith("valuation.methods.pb."):
                    forbidden += ("valuation.methods.pe", "valuation.methods.dcf", "valuation.forecast.corporate")
                if module.startswith(("valuation.methods.pe.", "valuation.methods.dcf.")):
                    forbidden += ("valuation.methods.pb", "valuation.forecast.financial")
                for node in ast.walk(ast.parse(path.read_text())):
                    if isinstance(node, ast.ImportFrom):
                        if node.module is None and not node.level:
                            continue
                        name = importlib.util.resolve_name("." * node.level + (node.module or ""), context)
                        targets = [name, *(f"{name}.{alias.name}" for alias in node.names)]
                    elif isinstance(node, ast.Import):
                        targets = [alias.name for alias in node.names]
                    else:
                        continue
                    for target in targets:
                        if any(target == prefix or target.startswith(prefix + ".") for prefix in forbidden):
                            errors.append(f"{module}:{node.lineno} -> {target}")
        self.assertFalse(errors, "\n".join(errors))

    def test_pe_data_consumers_load_without_workbook_package(self):
        script = """
import sys
import valuation.methods.corporate_spec
import valuation.methods.pe.peer_valuation.context
import valuation.methods.dcf.write
import valuation.report.research_dossier.snapshot

for prefix in ("valuation.report.workbook", "valuation.workbook", "valuation.pb"):
    assert not any(name == prefix or name.startswith(prefix + ".") for name in sys.modules), prefix
"""
        proc = subprocess.run([sys.executable, "-c", script], cwd=PROJECT_ROOT, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
