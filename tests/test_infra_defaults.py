"""Regression test for the S3 bucket default shared by the infra scripts.

setup_bucket.py uploads the FHIR bundles to a bucket, create_import_role.py
scopes the HealthLake import role to a bucket and saves it to state, and
run_import.py reads that bucket back to start the import. If those defaults
drift apart, a real-AWS run without S3_BUCKET set uploads to one bucket but
tries to import from another -- the import silently finds nothing. These tests
pin the default to a single shared constant and to .env.example."""
import pathlib

from common import aws_client
from infra import create_import_role, setup_bucket

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _env_example_bucket():
    for line in (ROOT / ".env.example").read_text().splitlines():
        if line.startswith("S3_BUCKET="):
            return line.split("=", 1)[1]
    return None


def test_default_s3_bucket_matches_env_example():
    assert aws_client.DEFAULT_S3_BUCKET == "health-fhir-demo"
    assert _env_example_bucket() == aws_client.DEFAULT_S3_BUCKET


def test_infra_scripts_share_the_same_default_bucket():
    assert setup_bucket.DEFAULT_S3_BUCKET == aws_client.DEFAULT_S3_BUCKET
    assert create_import_role.DEFAULT_S3_BUCKET == aws_client.DEFAULT_S3_BUCKET