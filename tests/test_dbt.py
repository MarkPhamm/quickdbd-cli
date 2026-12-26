"""`qdbd import dbt`."""

import json
import shlex
from pathlib import Path

import pytest

from quickdbd_cli.cli import main
from quickdbd_cli.dbt import HEADER, import_dbt, norm_type, quote, write_result
from quickdbd_cli.parser import compile_sources, encode

JAFFLE = Path(__file__).parent / "fixtures" / "jaffle"


def compiled(result):
    s = compile_sources(list(result.files.items()))
    assert s.errors == [], [d.format() for d in s.errors]
    return s


def rels(schema):
    return sorted(
        (r.a.table, r.a.column, r.a.card, r.b.table, r.b.column, r.b.card) for r in schema.valid_relationships()
    )


# ------------------------------------------------------------------ real dbt output (jaffle_shop)


def test_jaffle_shop_real_manifest():
    res = import_dbt(JAFFLE / "manifest.json")  # catalog.json picked up automatically
    s = compiled(res)
    assert res.tables == 8 and res.relationships == 1
    assert rels(s) == [("orders", "customer_id", "many", "customers", "customer_id", "one")]
    cust = s.tables["customers"].columns
    assert cust["customer_id"].pk and cust["customer_id"].type == "INTEGER"  # unique + not_null tests -> PK
    assert s.tables["customers"].comments[0].startswith("This table has basic information about a customer")
    assert cust["first_name"].comments == ["Customer's first name. PII."]
    assert s.tables["stg_payments"].columns["payment_id"].pk


def test_jaffle_without_catalog_has_no_types(tmp_path):
    (tmp_path / "manifest.json").write_text((JAFFLE / "manifest.json").read_text())
    s = compiled(import_dbt(tmp_path / "manifest.json"))
    assert s.tables["customers"].columns["customer_id"].type is None


# ------------------------------------------------------------------ synthetic manifest: edge cases


def node(uid, name, rt="model", pkg="shop", fqn=None, cols=None, desc="", constraints=None, path=None):
    return {
        "unique_id": uid,
        "resource_type": rt,
        "name": name,
        "package_name": pkg,
        "fqn": fqn or [pkg, name],
        "original_file_path": path or f"models/{name}.sql",
        "description": desc,
        "columns": {
            c: {"name": c, "description": "", "data_type": t, "constraints": cons or []} for c, t, cons in (cols or [])
        },
        "constraints": constraints or [],
    }


def test_rel(uid, child, col, parent, field, name="relationships"):
    return {
        "unique_id": uid,
        "resource_type": "test",
        "name": uid,
        "package_name": "shop",
        "attached_node": child,
        "column_name": col,
        "test_metadata": {"name": name, "kwargs": {"column_name": col, "field": field, "to": "ref('x')"}},
        "depends_on": {"nodes": [parent, child] if parent != child else [child]},
    }


test_rel.__test__ = False  # helper, not a pytest test


def simple(uid, child, col, kind):
    return {
        "unique_id": uid,
        "resource_type": "test",
        "name": uid,
        "package_name": "shop",
        "attached_node": child,
        "column_name": col,
        "test_metadata": {"name": kind, "kwargs": {"column_name": col}},
        "depends_on": {"nodes": [child]},
    }


def manifest():
    src = {
        "unique_id": "source.shop.raw.users",
        "resource_type": "source",
        "name": "users",
        "source_name": "raw",
        "package_name": "shop",
        "fqn": ["shop", "raw", "users"],
        "original_file_path": "models/sources.yml",
        "description": "Raw users # from the app",
        "columns": {"id": {"name": "id", "description": "", "data_type": "integer"}},
    }
    nodes = {
        "model.shop.customers": node(
            "model.shop.customers",
            "customers",
            fqn=["shop", "marts", "customers"],
            path="models/marts/customers.sql",
            desc="One row per customer",
            cols=[("customer_id", "integer", [{"type": "primary_key"}]), ("user_id", "integer", None)],
        ),
        "model.shop.orders": node(
            "model.shop.orders",
            "orders",
            fqn=["shop", "marts", "orders"],
            path="models/marts/orders.sql",
            cols=[
                ("order_id", "integer", None),
                ("customer_id", "integer", None),
                (
                    "billing_customer_id",
                    "integer",
                    [{"type": "foreign_key", "to": "ref('customers')", "to_columns": ["customer_id"]}],
                ),
                ("Order Total", "numeric(10, 2)", None),
                ("created_at", "timestamp without time zone", None),
            ],
        ),
        "model.shop.order_details": node(
            "model.shop.order_details",
            "order_details",
            fqn=["shop", "marts", "order_details"],
            cols=[("order_id", "integer", None)],
            constraints=[{"type": "foreign_key", "columns": ["order_id"], "expression": "orders (order_id)"}],
        ),
        "model.shop.stg_users": node(
            "model.shop.stg_users", "stg_users", fqn=["shop", "staging", "stg_users"], cols=[("id", "integer", None)]
        ),
        "model.other.customers": node("model.other.customers", "customers", pkg="other", cols=[("id", "int", None)]),
        "seed.shop.countries": node("seed.shop.countries", "countries", rt="seed", cols=[("code", "text", None)]),
        "test.u1": simple("test.u1", "model.shop.orders", "order_id", "unique"),
        "test.n1": simple("test.n1", "model.shop.orders", "order_id", "not_null"),
        "test.u2": simple("test.u2", "model.shop.order_details", "order_id", "unique"),
        "test.r1": test_rel("test.r1", "model.shop.orders", "customer_id", "model.shop.customers", "customer_id"),
        "test.r2": test_rel(
            "test.r2", "model.shop.customers", "user_id", "source.shop.raw.users", "id", name="relationships_where"
        ),
        "test.r3": test_rel("test.r3", "model.shop.stg_users", "id", "source.shop.raw.users", "id"),
    }
    return {"metadata": {"project_name": "shop"}, "nodes": nodes, "sources": {src["unique_id"]: src}}


def run(tmp_path, **kw):
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps(manifest()))
    return import_dbt(p, **kw)


def test_edge_cases(tmp_path):
    res = run(tmp_path)
    s = compiled(res)
    assert "customers" in s.tables and "other" not in str(list(s.tables))  # root package only by default
    src_id = encode("raw.users")
    assert s.tables[src_id].name == "raw.users"
    assert s.tables[src_id].comments == ["Raw users ＃ from the app"]  # '#' can't end the comment early
    orders = s.tables["orders"].columns
    assert orders["order_id"].pk and not orders["order_id"].unique  # unique+not_null -> PK
    assert s.tables["customers"].columns["customer_id"].pk  # primary_key constraint
    assert orders[encode("Order Total")].name == "Order Total" and orders[encode("Order Total")].type == "numeric(10,2)"
    assert orders["created_at"].type == "timestamp"
    assert rels(s) == sorted(
        [
            ("orders", "customer_id", "many", "customers", "customer_id", "one"),  # relationships test
            ("orders", "billing_customer_id", "many", "customers", "customer_id", "one"),  # column FK constraint
            ("order_details", "order_id", "one", "orders", "order_id", "one"),  # unique child -> one-to-one
            ("customers", "user_id", "many", src_id, "id", "one"),  # relationships_where to a source
            ("stg_users", "id", "many", src_id, "id", "one"),
        ]
    )
    assert res.relationships == 5


def test_all_packages_disambiguates_names(tmp_path):
    s = compiled(run(tmp_path, packages=["all"]))
    assert encode("other.customers") in s.tables and "customers" not in s.tables
    assert encode("shop.customers") in s.tables


def test_select_and_no_sources(tmp_path):
    res = run(tmp_path, select=["shop.marts.*"], sources=False)
    s = compiled(res)
    assert sorted(s.tables) == ["customers", "order_details", "orders"]
    assert any("not in selection" in x for x in res.skipped)


def test_select_folder_without_the_project_name(tmp_path):
    # dbt's fqn selector matches with or without the project name; the --help example is 'marts.*' (#359)
    s = compiled(run(tmp_path, select=["marts.*"], sources=False))
    assert sorted(s.tables) == ["customers", "order_details", "orders"]


def test_split_by_folder_and_stale_cleanup(tmp_path):
    res = run(tmp_path, split=True)
    assert sorted(res.files) == ["marts.txt", "seeds.txt", "sources.txt", "staging.txt"]
    out = tmp_path / "erd"
    out.mkdir()
    (out / "old.txt").write_text(HEADER + " from x\n")
    (out / "mine.txt").write_text("# hand-written\nT\n-\nA int\n")
    write_result(res, out)
    assert not (out / "old.txt").exists() and (out / "mine.txt").exists()
    compiled(res)  # cross-file references resolve


def test_cli_import_then_build(tmp_path, capsys):
    out = tmp_path / "erd"
    assert main(["import", "dbt", str(JAFFLE), "-o", str(out)]) == 0
    assert "8 tables, 1 relationship" in capsys.readouterr().out
    assert main(["build", str(out), "-o", str(tmp_path / "erd.html")]) == 0
    assert (tmp_path / "erd.html").stat().st_size > 10_000


def test_cli_bad_manifest(tmp_path, capsys):
    bad = tmp_path / "manifest.json"
    bad.write_text("{}")
    assert main(["import", "dbt", str(bad)]) == 2  # a bad input, not "no tables" (#361)
    assert "not a dbt manifest" in capsys.readouterr().err


def test_helpers():
    assert quote("order_id") == "order_id" and quote("Order Total") == '"Order Total"'
    assert norm_type("character varying(255)") == "varchar(255)"
    assert norm_type("NUMBER(38, 0)") == "NUMBER(38,0)"
    assert norm_type("struct<a int>") == "struct<a_int>"
    assert norm_type(None) is None


# ------------------------------------------------------------------ --infer-fks / --check


def test_infer_fks_on_jaffle():
    res = import_dbt(JAFFLE / "manifest.json", infer_fks=True)
    s = compiled(res)
    assert res.relationships == 4
    assert sorted(res.inferred) == [
        "raw_payments.order_id -> raw_orders.id",  # same raw_ prefix; parent key is plain `id`
        "stg_orders.customer_id -> stg_customers.customer_id",  # same stg_ prefix wins over marts customers
        "stg_payments.order_id -> stg_orders.order_id",
    ]
    assert "raw_orders.user_id" not in " ".join(res.inferred)  # no `users` table: nothing to link
    col = s.tables["stg_orders"].columns["customer_id"]
    assert col.fk and "inferred from the column name" in col.comments[-1]
    # declared relationships are untouched and not duplicated
    assert ("orders", "customer_id", "many", "customers", "customer_id", "one") in rels(s)


def infer_manifest():
    def m(uid, name, cols, fqn=None, pk=None):
        n = node(uid, name, fqn=fqn, cols=[(c, "int", [{"type": "primary_key"}] if c == pk else None) for c in cols])
        return n

    nodes = {
        "model.shop.dim_category": m("model.shop.dim_category", "dim_category", ["category_id"], pk="category_id"),
        "model.shop.categories": m(
            "model.shop.categories",
            "categories",
            ["category_id"],
            pk="category_id",
            fqn=["shop", "other", "categories"],
        ),
        "model.shop.fct_sales": m(
            "model.shop.fct_sales",
            "fct_sales",
            ["sale_id", "categoryId", "store_key", "owner_id", "region_id"],
            pk="sale_id",
        ),
        "model.shop.dim_stores": m("model.shop.dim_stores", "dim_stores", ["store_key"], pk="store_key"),
        "model.shop.people": m("model.shop.people", "people", ["id"]),
        "model.shop.owners_a": m("model.shop.owners_a", "a_owner", ["owner_id"], pk="owner_id"),
        "model.shop.dim_owner": m(
            "model.shop.dim_owner", "dim_owner", ["owner_id"], pk="owner_id", fqn=["shop", "x", "dim_owner"]
        ),
        "model.shop.dim_region": m("model.shop.dim_region", "dim_region", ["region_id"], pk="region_id"),
        "model.shop.dim_regions": m("model.shop.dim_regions", "dim_regions", ["region_id"], pk="region_id"),
        "model.shop.fct_owner": m(
            "model.shop.fct_owner", "fct_owner", ["owner_id"], pk="owner_id", fqn=["shop", "x", "fct_owner"]
        ),
    }
    return {"metadata": {"project_name": "shop"}, "nodes": nodes, "sources": {}}


def test_infer_rules(tmp_path):
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps(infer_manifest()))
    res = import_dbt(p, infer_fks=True)
    compiled(res)
    inferred = sorted(res.inferred)
    # camelCase `categoryId` -> category; both dim_category and categories match, the fct_ child's folder decides
    assert "fct_sales.categoryId -> dim_category.category_id" in inferred
    assert "fct_sales.store_key -> dim_stores.store_key" in inferred  # `_key` suffix, plural table
    # facts point at dimensions: dim_owner beats the same-layer fct_owner
    assert "fct_sales.owner_id -> dim_owner.owner_id" in inferred
    # region_id: dim_region and dim_regions tie on every rule -> skipped as ambiguous, never guessed
    assert not any(x.startswith("fct_sales.region_id") for x in inferred)
    assert any("fct_sales.region_id: ambiguous (dim_region, dim_regions)" in x for x in res.skipped)
    # single primary keys are never turned into FKs
    assert not any(x.startswith(("dim_category.", "dim_stores.")) for x in inferred)


def test_infer_upper_case_key_suffixes(tmp_path):
    # Snowflake catalogs give upper-case names: CUSTOMER_KEY / DATE_SK were never matched (#342)
    def m(name, cols, pk):
        return node(
            f"model.shop.{name}", name, cols=[(c, "int", [{"type": "primary_key"}] if c == pk else None) for c in cols]
        )

    nodes = {
        n["unique_id"]: n
        for n in (
            m("dim_customers", ["CUSTOMER_KEY"], "CUSTOMER_KEY"),
            m("dim_dates", ["DATE_SK"], "DATE_SK"),
            m("dim_stores", ["STORE_ID"], "STORE_ID"),
            m("fct_orders", ["ORDER_ID", "CUSTOMER_KEY", "DATE_SK", "STORE_ID", "VALID"], "ORDER_ID"),
        )
    }
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps({"metadata": {"project_name": "shop"}, "nodes": nodes, "sources": {}}))
    res = import_dbt(p, infer_fks=True)
    compiled(res)
    assert sorted(res.inferred) == [
        "fct_orders.CUSTOMER_KEY -> dim_customers.CUSTOMER_KEY",
        "fct_orders.DATE_SK -> dim_dates.DATE_SK",
        "fct_orders.STORE_ID -> dim_stores.STORE_ID",
    ]


def test_infer_never_links_two_tables_both_ways(tmp_path):
    # Two tables named after the same entity, each with the other's key column: link them once, not twice
    # (a second, reverse relationship made the generated schema fail to compile).
    nodes = {
        uid: node(uid, name, cols=[("refund_id", "int", None), ("amount", "int", None)])
        for uid, name in (("model.shop.stg_refund", "stg_refund"), ("model.shop.refunds", "refunds"))
    }
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps({"metadata": {"project_name": "shop"}, "nodes": nodes, "sources": {}}))
    res = import_dbt(p, infer_fks=True)
    compiled(res)
    assert len(res.inferred) == 1 and res.relationships == 1


def test_infer_off_by_default():
    res = import_dbt(JAFFLE / "manifest.json")
    assert res.inferred == [] and res.relationships == 1


def test_check_mode(tmp_path, capsys):
    out = tmp_path / "erd"
    assert main(["import", "dbt", str(JAFFLE), "-o", str(out), "--check"]) == 1  # nothing written yet
    assert "(missing)" in capsys.readouterr().err
    assert not out.exists()
    assert main(["import", "dbt", str(JAFFLE), "-o", str(out)]) == 0
    assert main(["import", "dbt", str(JAFFLE), "-o", str(out), "--check"]) == 0
    assert "Up to date" in capsys.readouterr().out
    assert main(["import", "dbt", str(JAFFLE), "-o", str(out), "--check", "--infer-fks"]) == 1
    err = capsys.readouterr().err
    assert "(out of date)" in err and "commit the result" in err
    (out / "old.txt").write_text(HEADER + " from x\n")
    assert main(["import", "dbt", str(JAFFLE), "-o", str(out), "--check"]) == 1
    assert "no longer generated" in capsys.readouterr().err


def test_own_non_utf8_file_in_the_output_folder_is_kept(tmp_path, capsys):
    # the stale-file scan read every *.txt as UTF-8 and crashed on the user's own Latin-1 notes (#341)
    out = tmp_path / "erd"
    out.mkdir()
    (out / "notes.txt").write_bytes(b"# caf\xe9 notes\n")
    assert main(["import", "dbt", str(JAFFLE), "-o", str(out)]) == 0
    assert (out / "notes.txt").read_bytes() == b"# caf\xe9 notes\n"
    assert main(["import", "dbt", str(JAFFLE), "-o", str(out), "--check"]) == 0
    assert "Up to date" in capsys.readouterr().out
    generated = sorted(p for p in out.glob("*.txt") if p.name != "notes.txt")[0]
    generated.write_bytes(b"\xff" + generated.read_bytes())  # a damaged generated file is out of date, not a crash
    assert main(["import", "dbt", str(JAFFLE), "-o", str(out), "--check"]) == 1
    assert "(out of date)" in capsys.readouterr().err
    single = tmp_path / "schema.txt"
    single.write_bytes(b"\xff")
    assert main(["import", "dbt", str(JAFFLE), "-o", str(single), "--check"]) == 1
    assert "(out of date)" in capsys.readouterr().err


def test_layer_names():
    from quickdbd_cli.dbt import _layer

    assert _layer("stg_orders") == ("stg_", "orders")
    assert _layer("stg_jaffle_shop__orders") == ("stg_", "orders")
    assert _layer("conformed__dim_airline") == ("dim_", "airline")
    assert _layer("airlines_reviews__fct_airline_review") == ("fct_", "airline_review")
    assert _layer("bronze__achievements") == ("bronze__", "achievements")
    assert _layer("customers") == ("", "customers")


def test_infer_with_source_qualified_names(tmp_path):
    def m(uid, name, cols, pk=None, fqn=None):
        return node(uid, name, fqn=fqn, cols=[(c, "int", [{"type": "primary_key"}] if c == pk else None) for c in cols])

    nodes = {
        "model.shop.stg_jaffle_shop__customers": m(
            "model.shop.stg_jaffle_shop__customers",
            "stg_jaffle_shop__customers",
            ["customer_id"],
            pk="customer_id",
            fqn=["shop", "staging", "c"],
        ),
        "model.shop.stg_jaffle_shop__orders": m(
            "model.shop.stg_jaffle_shop__orders",
            "stg_jaffle_shop__orders",
            ["order_id", "customer_id"],
            pk="order_id",
            fqn=["shop", "staging", "o"],
        ),
        "model.shop.stg_stripe__payments": m(
            "model.shop.stg_stripe__payments",
            "stg_stripe__payments",
            ["payment_id", "order_id"],
            pk="payment_id",
            fqn=["shop", "staging", "p"],
        ),
        "model.shop.dim_customers": m(
            "model.shop.dim_customers", "dim_customers", ["customer_id"], pk="customer_id", fqn=["shop", "marts", "d"]
        ),
        "model.shop.fct_orders": m(
            "model.shop.fct_orders",
            "fct_orders",
            ["order_id", "customer_id"],
            pk="order_id",
            fqn=["shop", "marts", "f"],
        ),
    }
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps({"metadata": {"project_name": "shop"}, "nodes": nodes, "sources": {}}))
    res = import_dbt(p, infer_fks=True)
    compiled(res)
    assert sorted(res.inferred) == [
        "fct_orders.customer_id -> dim_customers.customer_id",  # fact -> dimension
        "stg_jaffle_shop__orders.customer_id -> stg_jaffle_shop__customers.customer_id",  # same stg_ layer
        "stg_stripe__payments.order_id -> stg_jaffle_shop__orders.order_id",  # stg_ layer + staging folder
    ]


def test_hint_when_columns_unknown(tmp_path, capsys):
    p = tmp_path / "manifest.json"
    m = json.loads((JAFFLE / "manifest.json").read_text())
    for n in m["nodes"].values():
        n["columns"] = {}
    p.write_text(json.dumps(m))
    assert main(["import", "dbt", str(p), "-o", str(tmp_path / "erd")]) == 0
    err = capsys.readouterr().err
    assert "have no known columns" in err and "dbt docs generate" in err
    # with the catalog next to the manifest, no hint
    assert main(["import", "dbt", str(JAFFLE), "-o", str(tmp_path / "erd2")]) == 0
    assert "no known columns" not in capsys.readouterr().err


def test_build_or_check_on_a_manifest_points_to_import(tmp_path, capsys):
    for argv in (["check", str(JAFFLE / "manifest.json")], ["build", str(JAFFLE / "manifest.json"), "-o", "x.html"]):
        assert main(argv) == 2
        err = capsys.readouterr().err
        assert err.count("\n") == 1 and "qdbd import dbt" in err
    assert main(["build", str(JAFFLE), "-o", str(tmp_path / "x.html")]) == 2
    err = capsys.readouterr().err
    assert "no .txt or .dbml schema files" in err and "qdbd import dbt" in err


def test_empty_selection_is_an_error_and_keeps_files(tmp_path, capsys):
    out = tmp_path / "erd"
    assert main(["import", "dbt", str(JAFFLE), "-o", str(out)]) == 0
    before = sorted(p.name for p in out.iterdir())
    capsys.readouterr()
    assert main(["import", "dbt", str(JAFFLE), "-o", str(out), "--select", "typo*"]) == 1
    err = capsys.readouterr().err
    assert "no tables to import" in err and "typo*" in err
    assert sorted(p.name for p in out.iterdir()) == before
    assert main(["import", "dbt", str(JAFFLE), "-o", str(out), "--check", "--select", "typo*"]) == 1
    assert main(["import", "dbt", str(JAFFLE), "-o", str(tmp_path / "one.txt"), "--package", "nope"]) == 1
    err = capsys.readouterr().err
    assert "package nope" in err and "jaffle_shop" in err
    assert not (tmp_path / "one.txt").exists()


@pytest.mark.parametrize(
    ("data", "msg"),
    [
        (b"\xff\xfe{}", "not UTF-8"),
        (b"42", "not a JSON object"),
        (b"[]", "not a JSON object"),
        (b'{"nodes": []}', "not a dbt manifest"),
        (None, "no such file"),
    ],
)
def test_unreadable_manifest_is_an_input_error(tmp_path, capsys, data, msg):
    # a wrong or unreadable manifest is a bad input (exit 2), not a traceback or "no tables" (#361)
    manifest = tmp_path / "manifest.json"
    if data is not None:
        manifest.write_bytes(data)
    for extra in ([], ["--check"]):
        assert main(["import", "dbt", str(manifest), "-o", str(tmp_path / "s.txt"), *extra]) == 2
        err = capsys.readouterr().err
        assert err.startswith("error:") and msg in err and "Traceback" not in err


@pytest.mark.parametrize("data", [b"[]", b'{"nodes": 5}', b'{"sources": []}', b"\xff\xfe{}"])
def test_unreadable_catalog_is_an_input_error(tmp_path, capsys, data):
    catalog = tmp_path / "catalog.json"
    catalog.write_bytes(data)
    assert main(["import", "dbt", str(JAFFLE), "--catalog", str(catalog), "-o", str(tmp_path / "s.txt")]) == 2
    err = capsys.readouterr().err
    assert err.startswith("error:") and str(catalog) in err
    assert not (tmp_path / "s.txt").exists()


@pytest.mark.parametrize("name", ["schema.TXT", "schema.TxT"])
def test_uppercase_txt_output_is_one_file(tmp_path, capsys, name):
    # folders read A.TXT as a schema file (#240) and the extension treats it as one file: so does -o (#277)
    assert main(["import", "dbt", str(JAFFLE), "-o", str(tmp_path / "schema.txt")]) == 0
    out = tmp_path / name
    assert main(["import", "dbt", str(JAFFLE), "-o", str(out)]) == 0
    assert out.is_file()
    assert out.read_text(encoding="utf-8") == (tmp_path / "schema.txt").read_text(encoding="utf-8")
    capsys.readouterr()
    assert main(["import", "dbt", str(JAFFLE), "-o", str(out), "--check"]) == 0
    assert "Up to date" in capsys.readouterr().out


def test_versioned_models_get_one_table_per_version(tmp_path):
    def version(v):
        n = node(f"model.shop.dim_customers.v{v}", "dim_customers", cols=[("id", "integer", [{"type": "primary_key"}])])
        n.update(version=v, latest_version=2)
        return n

    def fk(col, target):
        return (col, "integer", [{"type": "foreign_key", "to": target, "to_columns": ["id"]}])

    orders = node(
        "model.shop.orders",
        "orders",
        cols=[fk("latest_id", "ref('dim_customers')"), fk("old_id", "ref('dim_customers', v=1)")],
    )
    nodes = {n["unique_id"]: n for n in (version(1), version(2), orders)}
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps({"metadata": {"project_name": "shop"}, "nodes": nodes, "sources": {}}))
    s = compiled(import_dbt(p))
    assert sorted(s.tables) == ["dim_customers_v1", "dim_customers_v2", "orders"]
    assert rels(s) == [
        ("orders", "latest_id", "many", "dim_customers_v2", "id", "one"),  # unversioned ref -> latest version
        ("orders", "old_id", "many", "dim_customers_v1", "id", "one"),
    ]


def test_ref_never_resolves_to_a_source_of_the_same_name(tmp_path):
    fk = [{"type": "foreign_key", "to": "ref('customers')", "to_columns": ["id"]}]
    nodes = {
        "model.shop.customers": node(
            "model.shop.customers", "customers", cols=[("id", "integer", [{"type": "primary_key"}])]
        ),
        "model.shop.orders": node("model.shop.orders", "orders", cols=[("customer_id", "integer", fk)]),
    }
    src = {
        "unique_id": "source.shop.raw.customers",
        "resource_type": "source",
        "name": "customers",
        "source_name": "raw",
        "package_name": "shop",
        "fqn": ["shop", "raw", "customers"],
        "columns": {"id": {"name": "id", "data_type": "integer"}},
    }
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps({"metadata": {"project_name": "shop"}, "nodes": nodes, "sources": {src["unique_id"]: src}}))
    res = import_dbt(p)
    assert rels(compiled(res)) == [("orders", "customer_id", "many", "customers", "id", "one")]
    assert res.skipped == []


def test_composite_foreign_key_constraint(tmp_path):
    pk = [{"type": "primary_key", "columns": ["order_id", "product_id"]}]
    items = node(
        "model.shop.order_items", "order_items", cols=[("order_id", "integer", None), ("product_id", "integer", None)]
    )
    items["constraints"] = pk
    ship = node(
        "model.shop.shipments",
        "shipments",
        cols=[("id", "integer", None), ("order_id", "integer", None), ("product_id", "integer", None)],
        constraints=[
            {
                "type": "foreign_key",
                "columns": ["order_id", "product_id"],
                "to": "ref('order_items')",
                "to_columns": ["order_id", "product_id"],
            },
            {
                "type": "foreign_key",
                "columns": ["id", "order_id"],
                "to": "ref('order_items')",
                "to_columns": ["order_id"],
            },
        ],
    )
    nodes = {n["unique_id"]: n for n in (items, ship)}
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps({"metadata": {"project_name": "shop"}, "nodes": nodes, "sources": {}}))
    res = import_dbt(p)
    assert rels(compiled(res)) == [
        ("shipments", "order_id", "many", "order_items", "order_id", "one"),
        ("shipments", "product_id", "many", "order_items", "product_id", "one"),
    ]
    assert res.skipped == ["shipments.(id, order_id): foreign_key has 2 column(s) but 1 target column(s)"]


def test_composite_foreign_key_expression(tmp_path):
    items = node(
        "model.shop.order_items", "order_items", cols=[("order_id", "integer", None), ("product_id", "integer", None)]
    )
    ship = node(
        "model.shop.shipments",
        "shipments",
        cols=[("order_id", "integer", None), ("product_id", "integer", None)],
        constraints=[
            {
                "type": "foreign_key",
                "columns": ["order_id", "product_id"],
                "expression": "order_items (order_id, product_id)",
            }
        ],
    )
    nodes = {n["unique_id"]: n for n in (items, ship)}
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps({"metadata": {"project_name": "shop"}, "nodes": nodes, "sources": {}}))
    assert rels(compiled(import_dbt(p))) == [
        ("shipments", "order_id", "many", "order_items", "order_id", "one"),
        ("shipments", "product_id", "many", "order_items", "product_id", "one"),
    ]


def test_foreign_key_to_a_compiled_relation_name(tmp_path):
    # dbt run/build/docs generate rewrite `to: ref('x')` as the relation name; dbt parse leaves ref().
    def fk(col, target, **extra):
        return (col, "integer", [{"type": "foreign_key", "to": target, "to_columns": ["id"], **extra}])

    cust = node("model.shop.customers", "customers", cols=[("id", "integer", [{"type": "primary_key"}])])
    cust["relation_name"] = '"shop"."main"."dim_customers"'  # aliased: the relation doesn't use the model name
    stg = node("model.shop.stg_customers", "stg_customers", cols=[("id", "integer", [{"type": "primary_key"}])])
    stg["relation_name"] = "analytics.staging.stg_customers"
    orders = node(
        "model.shop.orders",
        "orders",
        cols=[fk("customer_id", '"shop"."main"."dim_customers"'), fk("stg_id", "ANALYTICS.STAGING.STG_CUSTOMERS")],
        constraints=[
            {"type": "foreign_key", "columns": ["expr_id"], "expression": '"shop"."main"."dim_customers" (id)'}
        ],
    )
    orders["columns"]["expr_id"] = {"name": "expr_id", "data_type": "integer", "constraints": []}
    nodes = {n["unique_id"]: n for n in (cust, stg, orders)}
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps({"metadata": {"project_name": "shop"}, "nodes": nodes, "sources": {}}))
    res = import_dbt(p)
    assert res.skipped == []
    assert rels(compiled(res)) == [
        ("orders", "customer_id", "many", "customers", "id", "one"),
        ("orders", "expr_id", "many", "customers", "id", "one"),
        ("orders", "stg_id", "many", "stg_customers", "id", "one"),
    ]


def _fk_manifest(tmp_path, nodes):
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps({"metadata": {"project_name": "shop"}, "nodes": {n["unique_id"]: n for n in nodes}}))
    return p


def _fk_col(target):
    return ("cid", "integer", [{"type": "foreign_key", "to": target, "to_columns": ["id"]}])


def test_foreign_key_to_a_relation_in_another_schema_is_skipped(tmp_path):
    pk = [("id", "integer", [{"type": "primary_key"}])]
    cust = node("model.shop.customers", "customers", cols=pk)
    cust["relation_name"] = "warehouse.live.customers"

    def run_to(target):
        orders = node("model.shop.orders", "orders", cols=[_fk_col(target)])
        return import_dbt(_fk_manifest(tmp_path, [cust, orders]))

    archive = run_to("warehouse.archive.customers")
    assert rels(compiled(archive)) == []
    assert archive.skipped == ["orders.cid: foreign_key target 'warehouse.archive.customers' not found"]
    live = run_to("warehouse.live.customers")
    assert live.skipped == [] and rels(compiled(live)) == [("orders", "cid", "many", "customers", "id", "one")]
    assert rels(compiled(run_to("customers"))) == [("orders", "cid", "many", "customers", "id", "one")]  # unqualified
    # schema.table, as the dbt docs write `{{ target.schema }}.customers (id)` (#297)
    assert rels(compiled(run_to("live.customers"))) == [("orders", "cid", "many", "customers", "id", "one")]
    assert rels(compiled(run_to('"LIVE"."customers"'))) == [("orders", "cid", "many", "customers", "id", "one")]
    assert rels(compiled(run_to("archive.customers"))) == []


def test_schema_qualified_foreign_key_matching_two_relations_is_skipped(tmp_path):
    pk = [("id", "integer", [{"type": "primary_key"}])]
    a = node("model.shop.customers", "customers", cols=pk)
    a["relation_name"] = "dev.live.customers"
    b = node("model.shop.customers_copy", "customers_copy", cols=pk)
    b["relation_name"] = "prod.live.customers"
    orders = node("model.shop.orders", "orders", cols=[_fk_col("live.customers")])
    res = import_dbt(_fk_manifest(tmp_path, [a, b, orders]))
    assert rels(compiled(res)) == []
    assert res.skipped == ["orders.cid: foreign_key target 'live.customers' not found"]


def test_package_qualified_ref_picks_that_package(tmp_path):
    pk = [("id", "integer", [{"type": "primary_key"}])]
    shop = node("model.shop.customers", "customers", cols=pk)
    crm = node("model.crm.customers", "customers", pkg="crm", cols=pk)
    orders = node("model.shop.orders", "orders", cols=[_fk_col("ref('crm', 'customers')")])
    p = _fk_manifest(tmp_path, [shop, crm, orders])
    both = import_dbt(p, packages=["all"])
    assert rels(compiled(both)) == [("orders", "cid", "many", "crm46customers", "id", "one")]  # "." encodes to 46
    only_shop = import_dbt(p)  # crm excluded: must not fall back to shop.customers
    assert rels(compiled(only_shop)) == []
    assert only_shop.skipped == ["orders.cid: foreign_key target 'ref('crm', 'customers')' not found"]


def test_package_qualified_versioned_ref(tmp_path):
    pk = [("id", "integer", [{"type": "primary_key"}])]
    v1 = node("model.crm.customers.v1", "customers", pkg="crm", cols=pk)
    v2 = node("model.crm.customers.v2", "customers", pkg="crm", cols=pk)
    v1["version"], v2["version"] = 1, 2
    v1["fqn"], v2["fqn"] = ["crm", "customers", "v1"], ["crm", "customers", "v2"]
    shop = node("model.shop.customers", "customers", cols=pk)
    orders = node("model.shop.orders", "orders", cols=[_fk_col("ref('crm', 'customers', v=1)")])
    res = import_dbt(_fk_manifest(tmp_path, [v1, v2, shop, orders]), packages=["all"])
    assert [(r[0], r[3]) for r in rels(compiled(res))] == [("orders", "customers_v1")] and res.skipped == []


def test_one_column_of_a_composite_key_is_many_to_one(tmp_path):
    # order_items (order_id, line_no): order_id isn't unique on its own, so its FK is >-, not - (#298)
    def table(name, cols, pk):
        n = node(f"model.shop.{name}", name, cols=[(c, "integer", None) for c in cols])
        n["constraints"] = [{"type": "primary_key", "columns": pk}]
        return n

    def fk(col, target, tcol):
        return {"type": "foreign_key", "columns": [col], "to": f"ref('{target}')", "to_columns": [tcol]}

    orders, users = table("orders", ["order_id"], ["order_id"]), table("users", ["id"], ["id"])
    items = table("order_items", ["order_id", "line_no"], ["order_id", "line_no"])
    items["constraints"].append(fk("order_id", "orders", "order_id"))
    friends = table("friends", ["user_id", "friend_id"], ["user_id", "friend_id"])  # both point at users.id
    friends["constraints"] += [fk("user_id", "users", "id"), fk("friend_id", "users", "id")]
    detail = table("item_detail", ["order_id", "line_no"], ["order_id", "line_no"])  # the whole key: one-to-one
    detail["constraints"].append(
        {
            "type": "foreign_key",
            "columns": ["order_id", "line_no"],
            "to": "ref('order_items')",
            "to_columns": ["order_id", "line_no"],
        }
    )
    nodes = {n["unique_id"]: n for n in (orders, users, items, friends, detail)}
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps({"metadata": {"project_name": "shop"}, "nodes": nodes, "sources": {}}))
    assert sorted(rels(compiled(import_dbt(p)))) == [
        ("friends", "friend_id", "many", "users", "id", "one"),
        ("friends", "user_id", "many", "users", "id", "one"),
        ("item_detail", "line_no", "one", "order_items", "line_no", "one"),
        ("item_detail", "order_id", "one", "order_items", "order_id", "one"),
        ("order_items", "order_id", "many", "orders", "order_id", "one"),
    ]


def test_check_hint_repeats_output_options(tmp_path, capsys):
    """The suggested re-run must produce what the check compares against (#303)."""
    out = tmp_path / "erd"
    argv = ["import", "dbt", str(JAFFLE), "-o", str(out)]
    opts = ["--infer-fks", "--no-sources", "--select", "stg_*", "--select", "raw orders", "--package", "jaffle_shop"]
    assert main([*argv, "--check", *opts]) == 1
    err = capsys.readouterr().err
    hint = err.split("run `", 1)[1].split("`", 1)[0]
    assert hint.startswith("qdbd import dbt ")
    assert "--check" not in hint
    assert main(shlex.split(hint)[1:]) == 0  # following the hint ...
    capsys.readouterr()
    assert main([*argv, "--check", *opts]) == 0  # ... makes the same check pass


def test_tests_on_sql_expressions_add_no_columns(tmp_path):
    # dbt documents unique/not_null on an expression to test a combination of columns (#317)
    expr = "(country_code || '-' || order_id)"
    m = {
        "metadata": {"project_name": "shop"},
        "nodes": {
            "model.shop.orders": node(
                "model.shop.orders", "orders", cols=[("country_code", "text", None), ("order_id", "int", None)]
            ),
            "model.shop.lines": node("model.shop.lines", "lines", cols=[("order_id", "int", None)]),
            "test.u": simple("test.u", "model.shop.orders", expr, "unique"),
            "test.n": simple("test.n", "model.shop.orders", expr, "not_null"),
            "test.q1": simple("test.q1", "model.shop.lines", '"Line No"', "unique"),
            "test.q2": simple("test.q2", "model.shop.lines", '"Line No"', "not_null"),
            "test.r": test_rel("test.r", "model.shop.lines", "order_id + 0", "model.shop.orders", "order_id"),
        },
        "sources": {},
    }
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps(m))
    s = compiled(import_dbt(p))
    orders = s.tables["orders"]
    assert [c.name for c in orders.columns.values()] == ["country_code", "order_id"]
    assert not any(c.pk or c.unique for c in orders.columns.values())
    lines = s.tables["lines"]
    assert {c.name: c.pk for c in lines.columns.values()} == {"order_id": False, "line no": True}  # quoted: a column
    assert rels(s) == []
