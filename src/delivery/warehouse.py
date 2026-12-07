"""Run the SQL layer on Redshift (Data API) or DuckDB (local), with Jinja-rendered files."""
from __future__ import annotations

import re
import time
from pathlib import Path

import jinja2

ROOT = Path(__file__).resolve().parents[2]
SQL_DIR = ROOT / "sql"
CONFIG_DIR = ROOT / "config"
DEFAULTS = {"schema": "pv_delivery", "as_of": "2026-12-01", "trend_start": "2026-02-01"}
_ENV = jinja2.Environment(loader=jinja2.FileSystemLoader(str(SQL_DIR)), undefined=jinja2.StrictUndefined)


class DataQualityError(RuntimeError):
    pass


def render(file: str, **params) -> str:
    return _ENV.get_template(file).render(**{**DEFAULTS, **params})


def statements(sql: str) -> list[str]:
    out = []
    for chunk in re.split(r";\s*\n", sql + "\n"):
        body = "\n".join(l for l in chunk.splitlines() if not l.strip().startswith("--")).strip().rstrip(";")
        if body:
            out.append(body)
    return out


def checks(sql: str) -> list[tuple[str, str]]:
    found = []
    for block in re.split(r"^-- check:\s*", sql, flags=re.M)[1:]:
        name, _, query = block.partition("\n")
        found.append((name.strip(), statements(query)[0]))
    return found


def run_file(engine, file: str, **params) -> None:
    for stmt in statements(render(file, engine=engine.name, **params)):
        engine.execute(stmt)


def run_checks(engine, file: str, **params) -> dict[str, int]:
    results = {n: int(engine.scalar(q) or 0) for n, q in checks(render(file, engine=engine.name, **params))}
    failed = {k: v for k, v in results.items() if v}
    if failed:
        raise DataQualityError(f"{file}: {failed}")
    return results


class DuckDBEngine:
    name = "duckdb"

    def __init__(self, path: str = ":memory:"):
        import duckdb
        self.con = duckdb.connect(path)

    def execute(self, sql: str) -> None:
        self.con.execute(sql)

    def scalar(self, sql: str):
        row = self.con.execute(sql).fetchone()
        return row[0] if row else None

    def load_csvs(self, schema: str, raw_dir: Path, config_dir: Path) -> None:
        files = {"partners": raw_dir / "partners.csv", "deliveries": raw_dir / "deliveries.csv",
                 "events": raw_dir / "events.csv", "defect_catalog": config_dir / "defect_catalog.csv",
                 "packaging_checks": config_dir / "packaging_checks.csv"}
        for table, path in files.items():
            self.con.execute(f"DELETE FROM {schema}.{table}")
            self.con.execute(f"INSERT INTO {schema}.{table} BY NAME SELECT * FROM read_csv_auto('{path}', header=true)")

    def write_df(self, schema: str, table: str, df) -> None:
        self.con.execute(f"DELETE FROM {schema}.{table}")
        self.con.register("incoming", df)
        self.con.execute(f"INSERT INTO {schema}.{table} BY NAME SELECT * FROM incoming")
        self.con.unregister("incoming")

    def df(self, sql: str):
        return self.con.execute(sql).df()


class RedshiftDataEngine:
    """Runs SQL through the Redshift Data API (works with Redshift Serverless and provisioned)."""
    name = "redshift"

    def __init__(self, database: str, workgroup_name: str | None = None, cluster_identifier: str | None = None,
                 secret_arn: str | None = None, db_user: str | None = None, region: str | None = None):
        import boto3
        self.client = boto3.client("redshift-data", region_name=region)
        self.target = {"Database": database}
        if workgroup_name:
            self.target["WorkgroupName"] = workgroup_name
        if cluster_identifier:
            self.target["ClusterIdentifier"] = cluster_identifier
        if secret_arn:
            self.target["SecretArn"] = secret_arn
        if db_user:
            self.target["DbUser"] = db_user

    def _run(self, sql: str) -> str:
        sid = self.client.execute_statement(Sql=sql, **self.target)["Id"]
        while True:
            d = self.client.describe_statement(Id=sid)
            if d["Status"] == "FINISHED":
                return sid
            if d["Status"] in ("FAILED", "ABORTED"):
                raise RuntimeError(f"Redshift statement {d['Status']}: {d.get('Error')}\n{sql[:500]}")
            time.sleep(1)

    def execute(self, sql: str) -> None:
        self._run(sql)

    def scalar(self, sql: str):
        sid = self._run(sql)
        records = self.client.get_statement_result(Id=sid)["Records"]
        if not records:
            return None
        return next(iter(records[0][0].values()))
