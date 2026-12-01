from django.core.management import call_command


def test_openapi_schema_generates_without_warnings(tmp_path):
    out = tmp_path / "openapi.yaml"
    call_command("spectacular", "--file", str(out), "--validate", "--fail-on-warn")
    schema = out.read_text()
    for path in ("/api/carts/{cart_id}/checkout:", "/api/admin/coupons:", "/api/admin/report:"):
        assert path in schema
