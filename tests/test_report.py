#
# Copyright 2018 Red Hat, Inc.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
import base64
import calendar
import csv
import datetime
import json
import os
import re
import shutil
import tarfile
from io import StringIO
from multiprocessing import get_context
from pathlib import Path
from tempfile import gettempdir
from tempfile import mkdtemp
from tempfile import NamedTemporaryFile
from tempfile import TemporaryDirectory
from traceback import format_exc
from unittest import TestCase
from unittest.mock import ANY
from unittest.mock import patch

import faker
from dateutil.relativedelta import relativedelta

from nise.__main__ import fix_dates
from nise.generators.ocp import (
    OCP_ROS_USAGE,
    OCP_ROS_NAMESPACE_USAGE,
    OCP_POD_USAGE,
    OCP_STORAGE_USAGE,
    OCP_NODE_LABEL,
    OCP_NAMESPACE_LABEL,
    OCP_VM_USAGE,
    OCP_GPU_USAGE,
)
from nise.generators.ocp.ocp_generator import COST_OCP_REPORT_TYPE_TO_COLS
from nise.generators.ocp.ocp_generator import OCP_REPORT_TYPE_TO_COLS
from nise.manifest import ocp_generate_manifest as real_ocp_generate_manifest
from nise.report import _convert_bytes
from nise.report import _create_generator_dates_from_yaml
from nise.report import _create_month_list
from nise.report import _generate_azure_filename
from nise.report import _get_generators
from nise.report import _get_jsonl_generators
from nise.report import _remove_files
from nise.report import _tar_gzip_report
from nise.report import _write_csv
from nise.report import _write_jsonl
from nise.report import _write_manifest
from nise.report import aws_create_marketplace_report
from nise.report import aws_create_report
from nise.report import azure_create_report
from nise.report import create_temporary_copy
from nise.report import default_currency
from nise.report import gcp_create_report
from nise.report import gcp_route_file
from nise.report import OCP_REPORT_TYPE_FILE_PREFIX
from nise.report import ocp_create_report
from nise.report import ocp_route_file
from nise.report import post_payload_to_ingest_service
from nise.report import write_gcp_file

fake = faker.Faker()


def _run_concurrent_ocp_upload(connection, work_dir, temp_dir, marker, upload_option):  # noqa: C901
    """Generate marked CSVs in a child process, pausing at both original race windows."""
    try:
        os.chdir(work_dir)
        source_paths = []
        uploads = []

        class MarkerGenerator:
            def __init__(self, *args):
                self.ocp_report_generation = OCP_REPORT_TYPE_TO_COLS

            def generate_data(self, report_type):
                for _ in range(3):
                    yield {"node": marker, "namespace": marker}

        def record_csv(output_file, data, header):
            source_paths.append(output_file)
            _write_csv(output_file, data, header)

        def synchronize(phase, payload):
            connection.send((phase, payload))
            if not connection.poll(60):
                raise TimeoutError(f"Parent did not release {phase}")
            connection.recv()

        first_copy = True

        def synchronized_copy(source, filename, directory):
            nonlocal first_copy
            if first_copy:
                first_copy = False
                # Both runs must finish writing sources before either reads them for staging.
                synchronize("sources_ready", source_paths)
            result = create_temporary_copy(source, filename, directory)
            if filename == "manifest.json":
                # Both manifests must be staged before either run builds an archive.
                synchronize("manifest_ready", result)
            return result

        def capture_upload(destination, archive_path, key=None):
            with tarfile.open(archive_path, "r:gz") as archive:
                members = {os.path.basename(member.name): member for member in archive if member.isfile()}
                manifest = json.load(archive.extractfile(members.pop("manifest.json")))
                csv_markers = {}
                for name, member in members.items():
                    rows = csv.DictReader(StringIO(archive.extractfile(member).read().decode()))
                    csv_markers[name] = [row.get("node") or row.get("namespace") for row in rows]
                uploads.append((manifest, csv_markers, key))

        options = {
            "start_date": datetime.datetime(2024, 1, 2, tzinfo=datetime.UTC),
            "end_date": datetime.datetime(2024, 1, 3, tzinfo=datetime.UTC),
            "ocp_cluster_id": "parallel-test",
            "ros_ocp_info": True,
            "row_limit": 2,
            "write_monthly": False,
            upload_option: "mock-upload",
        }
        with (
            patch("tempfile.tempdir", temp_dir),
            patch("nise.report.OCPGenerator", MarkerGenerator),
            patch("nise.report._write_csv", record_csv),
            patch("nise.report.create_temporary_copy", synchronized_copy),
            patch("nise.report.ocp_route_file", capture_upload),
            patch("nise.report.ocp_route_file_minio", capture_upload),
        ):
            ocp_create_report(options)
        connection.send(("complete", uploads))
    except Exception:
        connection.send(("error", format_exc()))
    finally:
        connection.close()


class MiscReportTestCase(TestCase):
    """
    TestCase class for report functions
    """

    def test_convert_bytes(self):
        """Test the _convert_bytes method."""
        expected = "5.0 GB"
        result = _convert_bytes(5368709120)
        self.assertEqual(expected, str(result))
        # The covert function can't handle a number outside of TB
        expected = None
        petabyte_value = 100000000000000000000
        result = _convert_bytes(petabyte_value)
        self.assertEqual(result, expected)

    def test_write_csv(self):
        """Test the writing of the CSV data."""
        temp_file = NamedTemporaryFile(mode="w", delete=False)
        headers = ["col1", "col2"]
        data = [{"col1": "r1c1", "col2": "r1c2"}, {"col1": "r2c1", "col2": "r2c2"}]
        _write_csv(temp_file.name, data, headers)
        self.assertTrue(os.path.exists(temp_file.name))
        os.remove(temp_file.name)

    def test_write_jsonl(self):
        """Test the writing of the jsonl data."""
        temp_file = NamedTemporaryFile(mode="w", delete=False)
        data = [{"col1": "r1c1", "col2": "r1c2"}, {"col1": "r2c1", "col2": "r2c2"}]
        _write_jsonl(temp_file.name, data)
        self.assertTrue(os.path.exists(temp_file.name))
        os.remove(temp_file.name)

    def test_remove_files(self):
        """Test to see if files are deleted."""
        temp_file = NamedTemporaryFile(mode="w", delete=False)
        headers = ["col1", "col2"]
        data = [{"col1": "r1c1", "col2": "r1c2"}, {"col1": "r2c1", "col2": "r2c2"}]
        _write_csv(temp_file.name, data, headers)
        self.assertTrue(os.path.exists(temp_file.name))
        _remove_files([temp_file.name])
        self.assertFalse(os.path.exists(temp_file.name))

    def test_remove_file_not_found(self):
        """Test file not found exception."""
        self.assertRaises(FileNotFoundError, _remove_files, ["error"])

    def test_tar_gzip_report_drops_owner_ids(self):
        """Test that archives carry no owner IDs, so pod UIDs do not add PAX uid/gid records."""
        original_gettarinfo = tarfile.TarFile.gettarinfo

        def openshift_owner(archive, *args, **kwargs):
            # OpenShift assigns pod UIDs such as 1000680000, which do not fit the USTAR field.
            tarinfo = original_gettarinfo(archive, *args, **kwargs)
            tarinfo.uid = tarinfo.gid = 1000680000
            tarinfo.uname = tarinfo.gname = "openshift"
            return tarinfo

        with TemporaryDirectory() as temp_dir:
            Path(temp_dir, "manifest.json").write_text("{}")
            Path(temp_dir, "report.csv").write_text("a,b\n1,2\n")
            with patch.object(tarfile.TarFile, "gettarinfo", autospec=True, side_effect=openshift_owner):
                archive_path = _tar_gzip_report(temp_dir)
        try:
            with tarfile.open(archive_path, "r:gz") as archive:
                members = archive.getmembers()
        finally:
            os.remove(archive_path)

        self.assertEqual({m.name for m in members if m.isfile()}, {"manifest.json", "report.csv"})
        for member in members:
            with self.subTest(member=member.name):
                self.assertEqual((member.uid, member.gid, member.uname, member.gname), (0, 0, "", ""))
                self.assertFalse({"uid", "gid", "uname", "gname"} & member.pax_headers.keys())

    def test_write_manifest(self):
        """Test the writing of the manifest data."""
        data = '[{"col1": "r1c1", "col2": "r1c2"},{"col1": "r2c1", "col2": "r2c2"}]'
        manifest_path = _write_manifest(data)
        self.assertTrue(os.path.exists(manifest_path))
        os.remove(manifest_path)

    def test_create_generator_for_dates_from_yaml(self):
        """Test helper function for generating dates."""
        month = {
            "start": datetime.datetime(2021, 6, 30, 0, 0),
            "end": datetime.datetime(2021, 6, 30, 23, 59),
        }

        attributes = {
            "start_date": datetime.datetime(2021, 6, 30, 0, 0),
            "end_date": datetime.datetime(2021, 7, 29, 15, 0),
        }

        start_date, end_date = _create_generator_dates_from_yaml(attributes, month)

        self.assertEqual(start_date, datetime.datetime(2021, 6, 30, 0, 0))
        self.assertEqual(end_date, datetime.datetime(2021, 6, 30, 23, 59))

    def test_create_generator_for_dates_from_yaml_within_month(self):
        month = {
            "start": datetime.datetime(2023, 5, 1, 0, 0),
            "end": datetime.datetime(2023, 5, 31, 23, 59),
        }

        attributes = {
            "start_date": datetime.datetime(2023, 5, 5, 0, 0),
            "end_date": datetime.datetime(2023, 5, 15, 15, 0),
        }

        start_date, end_date = _create_generator_dates_from_yaml(attributes, month)

        self.assertEqual(start_date, datetime.datetime(2023, 5, 5, 0, 0))
        self.assertEqual(end_date, datetime.datetime(2023, 5, 15, 15, 0))

    def test_create_generator_for_dates_from_yaml_within_month_before_month_start(self):
        month = {
            "start": datetime.datetime(2023, 5, 1, 0, 0),
            "end": datetime.datetime(2023, 5, 31, 23, 59),
        }

        attributes = {
            "start_date": datetime.datetime(2023, 4, 5, 0, 0),
            "end_date": datetime.datetime(2023, 5, 15, 15, 0),
        }

        start_date, end_date = _create_generator_dates_from_yaml(attributes, month)

        self.assertEqual(start_date, datetime.datetime(2023, 5, 1, 0, 0))
        self.assertEqual(end_date, datetime.datetime(2023, 5, 15, 15, 0))

    def test_create_generator_for_dates_from_yaml_within_month_ends_next_month(self):
        month = {
            "start": datetime.datetime(2023, 5, 1, 0, 0),
            "end": datetime.datetime(2023, 5, 31, 23, 59),
        }

        attributes = {
            "start_date": datetime.datetime(2023, 5, 5, 0, 0),
            "end_date": datetime.datetime(2023, 8, 15, 15, 0),
        }

        start_date, end_date = _create_generator_dates_from_yaml(attributes, month)

        self.assertEqual(start_date, datetime.datetime(2023, 5, 5, 0, 0))
        self.assertEqual(end_date, datetime.datetime(2023, 5, 31, 23, 59))

    def test_create_generator_for_dates_from_yaml_first_month(self):
        """Test that correct dates are generated on the first of the month"""
        previous_month = {
            "start": datetime.datetime(2024, 2, 1, 0, 0, tzinfo=datetime.UTC),
            "end": datetime.datetime(2024, 3, 1, 0, 0, tzinfo=datetime.UTC),
        }
        current_month = {
            "start": datetime.datetime(2024, 3, 1, 0, 0, tzinfo=datetime.UTC),
            "end": datetime.datetime(2024, 4, 1, 0, 0, tzinfo=datetime.UTC),
        }

        attributes = {
            "start_date": datetime.datetime(2024, 2, 1, 0, 0, tzinfo=datetime.UTC),
            "end_date": datetime.datetime(2024, 3, 1, 23, 0, tzinfo=datetime.UTC),
        }

        start_date_previous, end_date_previous = _create_generator_dates_from_yaml(attributes, previous_month)

        self.assertEqual(start_date_previous, datetime.datetime(2024, 2, 1, 0, 0, tzinfo=datetime.UTC))
        self.assertEqual(end_date_previous, datetime.datetime(2024, 3, 1, 0, 0, tzinfo=datetime.UTC))

        start_date_current, end_date_current = _create_generator_dates_from_yaml(attributes, current_month)

        self.assertEqual(start_date_current, datetime.datetime(2024, 3, 1, 0, 0, tzinfo=datetime.UTC))
        self.assertEqual(end_date_current, datetime.datetime(2024, 3, 1, 23, 0, tzinfo=datetime.UTC))

    def test_create_generator_for_dates_from_yaml_middle_month(self):
        """Test helper function for generating dates verifying the middle month in a 3 month range."""
        month = {
            "start": datetime.datetime(2021, 6, 30, 0, 0),
            "end": datetime.datetime(2021, 6, 30, 23, 59),
        }

        attributes = {
            "start_date": datetime.datetime(2021, 5, 31, 0, 0),
            "end_date": datetime.datetime(2021, 7, 29, 15, 0),
        }

        start_date, end_date = _create_generator_dates_from_yaml(attributes, month)

        self.assertEqual(start_date, datetime.datetime(2021, 6, 30, 0, 0))
        self.assertEqual(end_date, datetime.datetime(2021, 6, 30, 23, 59))

    def test_create_month_list(self):
        """Test to create month lists."""
        self.maxDiff = None
        test_matrix = [
            {
                "start_date": datetime.datetime(year=2018, month=1, day=15),
                "end_date": datetime.datetime(year=2018, month=1, day=30, hour=23, minute=59),
                "expected_list": [
                    {
                        "name": "January",
                        "start": datetime.datetime(year=2018, month=1, day=15, tzinfo=datetime.UTC),
                        "end": datetime.datetime(year=2018, month=1, day=30, hour=23, minute=59, tzinfo=datetime.UTC),
                    }
                ],
            },
            {
                "start_date": datetime.datetime(year=2018, month=11, day=15),
                "end_date": datetime.datetime(year=2019, month=1, day=5, hour=23, minute=59),
                "expected_list": [
                    {
                        "name": "November",
                        "start": datetime.datetime(year=2018, month=11, day=15, tzinfo=datetime.UTC),
                        "end": datetime.datetime(year=2018, month=12, day=1, hour=0, minute=0, tzinfo=datetime.UTC),
                    },
                    {
                        "name": "December",
                        "start": datetime.datetime(year=2018, month=12, day=1, tzinfo=datetime.UTC),
                        "end": datetime.datetime(year=2019, month=1, day=1, hour=0, minute=0, tzinfo=datetime.UTC),
                    },
                    {
                        "name": "January",
                        "start": datetime.datetime(year=2019, month=1, day=1, tzinfo=datetime.UTC),
                        "end": datetime.datetime(year=2019, month=1, day=5, hour=23, minute=59, tzinfo=datetime.UTC),
                    },
                ],
            },
            {
                "start_date": datetime.datetime(year=2021, month=6, day=1),
                "end_date": datetime.datetime(year=2021, month=7, day=29),
                "expected_list": [
                    {
                        "name": "June",
                        "start": datetime.datetime(year=2021, month=6, day=1, tzinfo=datetime.UTC),
                        "end": datetime.datetime(year=2021, month=7, day=1, hour=0, minute=0, tzinfo=datetime.UTC),
                    },
                    {
                        "name": "July",
                        "start": datetime.datetime(year=2021, month=7, day=1, tzinfo=datetime.UTC),
                        "end": datetime.datetime(year=2021, month=7, day=29, hour=0, minute=0, tzinfo=datetime.UTC),
                    },
                ],
            },
            {
                # FIXME
                #
                # When the start_date hour=0, this fails because there is an extra entry in the output.
                #
                # Output when start_date hour=0 on a month boundary:
                #    [
                #        {
                #            'name': 'July',
                #            'start': datetime.datetime(2023, 7, 31, 0, 0, tzinfo=datetime.timezone.utc),
                #            'end': datetime.datetime(2023, 8, 1, 0, 0, tzinfo=datetime.timezone.utc)
                #        },
                #        {
                #            'name': 'August',
                #            'start': datetime.datetime(2023, 8, 1, 0, 0, tzinfo=datetime.timezone.utc),
                #            'end': datetime.datetime(2023, 8, 1, 0, 0, tzinfo=datetime.timezone.utc)
                #        },
                #    ]
                #
                "start_date": datetime.datetime(year=2023, month=7, day=31, hour=1),  # Failure when hour=0
                "end_date": datetime.datetime(year=2023, month=8, day=1),
                "expected_list": [
                    {
                        "name": "July",
                        "start": datetime.datetime(year=2023, month=7, day=31, hour=1, minute=0, tzinfo=datetime.UTC),
                        "end": datetime.datetime(year=2023, month=8, day=1, hour=0, minute=0, tzinfo=datetime.UTC),
                    },
                    # {
                    #     "name": "August",
                    #     "start": datetime.datetime(
                    #         year=2023, month=8, day=1, hour=0, minute=0, tzinfo=datetime.timezone.utc
                    #     ),
                    #     "end": datetime.datetime(
                    #         year=2023, month=8, day=1, hour=0, minute=0, tzinfo=datetime.timezone.utc
                    #     )
                    # },
                ],
            },
        ]

        for test_case in test_matrix:
            with self.subTest(test=test_case):
                output = _create_month_list(test_case["start_date"], test_case["end_date"])
                self.assertCountEqual(output, test_case["expected_list"])

    def test_get_generators(self):
        """Test the _get_generators helper function."""
        generators = _get_generators(None)
        self.assertEqual(generators, [])

        generator_list = [{"EC2Generator": {"start_date": "2019-01-21", "end_date": "2019-01-22"}}]
        generators = _get_generators(generator_list)

        self.assertIsNotNone(generators)
        self.assertEqual(len(generators), 1)

        self.assertIsInstance(generators[0].get("attributes").get("start_date"), datetime.datetime)
        self.assertIsInstance(generators[0].get("attributes").get("end_date"), datetime.datetime)
        self.assertEqual(generators[0].get("attributes").get("start_date").month, 1)
        self.assertEqual(generators[0].get("attributes").get("start_date").day, 21)
        self.assertEqual(generators[0].get("attributes").get("start_date").year, 2019)
        self.assertEqual(generators[0].get("attributes").get("end_date").month, 1)
        self.assertEqual(generators[0].get("attributes").get("end_date").day, 22)
        self.assertEqual(generators[0].get("attributes").get("end_date").year, 2019)

    def test_get_jsonl_generators(self):
        """Test the _get_jsonl_generators helper function."""
        generators = _get_jsonl_generators(None)
        self.assertEqual(generators, [])

        generator_list = [{"ComputeEngineGenerator": {"start_date": "2019-01-21", "end_date": "2019-01-22"}}]
        generators = _get_jsonl_generators(generator_list)

        self.assertIsNotNone(generators)
        self.assertEqual(len(generators), 1)

        self.assertIsInstance(generators[0].get("attributes").get("start_date"), datetime.datetime)
        self.assertIsInstance(generators[0].get("attributes").get("end_date"), datetime.datetime)
        self.assertEqual(generators[0].get("attributes").get("start_date").month, 1)
        self.assertEqual(generators[0].get("attributes").get("start_date").day, 21)
        self.assertEqual(generators[0].get("attributes").get("start_date").year, 2019)
        self.assertEqual(generators[0].get("attributes").get("end_date").month, 1)
        self.assertEqual(generators[0].get("attributes").get("end_date").day, 22)
        self.assertEqual(generators[0].get("attributes").get("end_date").year, 2019)

    @patch.dict(os.environ, {"INSIGHTS_ACCOUNT_ID": "12345", "INSIGHTS_ORG_ID": "54321"})
    @patch("nise.report.requests.post")
    def test_post_payload_to_ingest_service_with_identity_header(self, mock_post):
        """Test that the identity header path is taken."""
        insights_account_id = os.environ.get("INSIGHTS_ACCOUNT_ID")
        insights_org_id = os.environ.get("INSIGHTS_ORG_ID")
        content_type = "application/vnd.redhat.hccm.tar+tgz"

        temp_file = NamedTemporaryFile(mode="w", delete=False)
        headers = ["col1", "col2"]
        data = [{"col1": "r1c1", "col2": "r1c2"}, {"col1": "r2c1", "col2": "r2c2"}]
        _write_csv(temp_file.name, data, headers)

        insights_upload = {}
        header = {
            "identity": {
                "account_number": insights_account_id,
                "org_id": insights_org_id,
                "internal": {"org_id": insights_org_id},
                "type": content_type,
            }
        }
        headers = {"x-rh-identity": base64.b64encode(json.dumps(header).encode("UTF-8"))}

        post_payload_to_ingest_service(insights_upload, temp_file.name)
        self.assertEqual(mock_post.call_args[1].get("headers"), headers)
        self.assertNotIn("auth", mock_post.call_args[1])

    @patch.dict(os.environ, {"INSIGHTS_USER": "12345", "INSIGHTS_PASSWORD": "54321"})
    @patch("nise.report.requests.post")
    def test_post_payload_to_ingest_service_with_basic_auth(self, mock_post):
        """Test that the basic auth path is taken."""
        insights_user = os.environ.get("INSIGHTS_USER")
        insights_password = os.environ.get("INSIGHTS_PASSWORD")

        temp_file = NamedTemporaryFile(mode="w", delete=False)
        headers = ["col1", "col2"]
        data = [{"col1": "r1c1", "col2": "r1c2"}, {"col1": "r2c1", "col2": "r2c2"}]
        _write_csv(temp_file.name, data, headers)

        insights_upload = {}

        auth = (insights_user, insights_password)

        post_payload_to_ingest_service(insights_upload, temp_file.name)
        self.assertEqual(mock_post.call_args[1].get("auth"), auth)
        self.assertNotIn("headers", mock_post.call_args[1])

    @patch.dict(os.environ, {"HCC_SERVICE_ACCOUNT_ID": "12345", "HCC_SERVICE_ACCOUNT_SECRET": "54321"})
    @patch("nise.report.requests.post")
    def test_post_payload_to_ingest_service_with_service_account(self, mock_post):
        """Test that the service account path is taken."""
        temp_file = NamedTemporaryFile(mode="w", delete=False)
        headers = ["col1", "col2"]
        data = [{"col1": "r1c1", "col2": "r1c2"}, {"col1": "r2c1", "col2": "r2c2"}]
        _write_csv(temp_file.name, data, headers)

        insights_upload = {}
        data = {}

        post_payload_to_ingest_service(insights_upload, temp_file.name)
        self.assertEqual(mock_post.call_args[1].get("data"), data)

    @patch.dict(os.environ, {"HCC_SERVICE_ACCOUNT_ID": "12345", "HCC_SERVICE_ACCOUNT_SECRET": "54321"})
    @patch("nise.report.requests.post")
    def test_post_payload_to_ingest_service_oauth_token_failure(self, mock_post):
        """Test that RequestException is raised when OAuth token request fails."""
        import requests

        temp_file = NamedTemporaryFile(mode="w", delete=False)
        headers = ["col1", "col2"]
        data = [{"col1": "r1c1", "col2": "r1c2"}, {"col1": "r2c1", "col2": "r2c2"}]
        _write_csv(temp_file.name, data, headers)

        mock_post.side_effect = requests.exceptions.RequestException("Token request failed")

        with self.assertRaises(requests.exceptions.RequestException):
            post_payload_to_ingest_service("http://test-upload", temp_file.name)

        os.remove(temp_file.name)

    @patch.dict(os.environ, {"HCC_SERVICE_ACCOUNT_ID": "12345", "HCC_SERVICE_ACCOUNT_SECRET": "54321"})
    @patch("nise.report.time.sleep")
    @patch("nise.report.requests.post")
    def test_post_payload_to_ingest_service_oauth_token_ssl_error_retry_success(self, mock_post, mock_sleep):
        """Test that an SSL error during OAuth token acquisition is retried and then succeeds."""
        import requests

        temp_file = NamedTemporaryFile(mode="w", delete=False)
        headers = ["col1", "col2"]
        data = [{"col1": "r1c1", "col2": "r1c2"}, {"col1": "r2c1", "col2": "r2c2"}]
        _write_csv(temp_file.name, data, headers)

        mock_token_response = type(
            "MockTokenResponse",
            (),
            {"raise_for_status": lambda self: None, "json": lambda self: {"access_token": "test-token"}},
        )()
        mock_upload_response = type("MockResponse", (), {"status_code": 202})()
        mock_post.side_effect = [
            requests.exceptions.SSLError("EOF occurred in violation of protocol"),
            requests.exceptions.SSLError("EOF occurred in violation of protocol"),
            mock_token_response,
            mock_upload_response,
        ]

        response = post_payload_to_ingest_service(
            "http://test-upload", temp_file.name, max_retries=3, initial_backoff=1
        )

        self.assertEqual(response.status_code, 202)
        # 3 token attempts (2 failed, 1 succeeded) followed by 1 upload
        self.assertEqual(mock_post.call_count, 4)
        self.assertEqual(mock_sleep.call_count, 2)
        mock_sleep.assert_any_call(1)
        mock_sleep.assert_any_call(2)
        # The token from the successful retry is the one actually used to upload
        self.assertEqual(mock_post.call_args[1].get("headers"), {"Authorization": "Bearer test-token"})

        os.remove(temp_file.name)

    @patch.dict(os.environ, {"HCC_SERVICE_ACCOUNT_ID": "12345", "HCC_SERVICE_ACCOUNT_SECRET": "54321"})
    @patch("nise.report.time.sleep")
    @patch("nise.report.requests.post")
    def test_post_payload_to_ingest_service_oauth_token_ssl_error_exhausted_retries(self, mock_post, mock_sleep):
        """Test that a persistent SSL error during OAuth token acquisition raises after all retries."""
        import requests

        temp_file = NamedTemporaryFile(mode="w", delete=False)
        headers = ["col1", "col2"]
        data = [{"col1": "r1c1", "col2": "r1c2"}, {"col1": "r2c1", "col2": "r2c2"}]
        _write_csv(temp_file.name, data, headers)

        mock_post.side_effect = requests.exceptions.SSLError("EOF occurred in violation of protocol")

        with self.assertRaises(requests.exceptions.SSLError):
            post_payload_to_ingest_service("http://test-upload", temp_file.name, max_retries=2, initial_backoff=1)

        # Never reaches the upload, so all calls are token attempts
        self.assertEqual(mock_post.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)

        os.remove(temp_file.name)

    @patch.dict(os.environ, {"INSIGHTS_USER": "12345", "INSIGHTS_PASSWORD": "54321"})
    @patch("nise.report.time.sleep")
    @patch("nise.report.requests.post")
    def test_post_payload_to_ingest_service_connection_error_retry_success(self, mock_post, mock_sleep):
        """Test that ConnectionError triggers retry and eventually succeeds."""
        import requests

        temp_file = NamedTemporaryFile(mode="w", delete=False)
        headers = ["col1", "col2"]
        data = [{"col1": "r1c1", "col2": "r1c2"}, {"col1": "r2c1", "col2": "r2c2"}]
        _write_csv(temp_file.name, data, headers)

        mock_response = type("MockResponse", (), {"status_code": 202})()
        mock_post.side_effect = [
            requests.exceptions.ConnectionError("Connection refused"),
            requests.exceptions.ConnectionError("Connection refused"),
            mock_response,
        ]

        response = post_payload_to_ingest_service(
            "http://test-upload", temp_file.name, max_retries=3, initial_backoff=1
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(mock_post.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)
        mock_sleep.assert_any_call(1)
        mock_sleep.assert_any_call(2)

        os.remove(temp_file.name)

    @patch.dict(os.environ, {"INSIGHTS_USER": "12345", "INSIGHTS_PASSWORD": "54321"})
    @patch("nise.report.time.sleep")
    @patch("nise.report.requests.post")
    def test_post_payload_to_ingest_service_connection_error_exhausted_retries(self, mock_post, mock_sleep):
        """Test that ConnectionError raises after exhausting all retries."""
        import requests

        temp_file = NamedTemporaryFile(mode="w", delete=False)
        headers = ["col1", "col2"]
        data = [{"col1": "r1c1", "col2": "r1c2"}, {"col1": "r2c1", "col2": "r2c2"}]
        _write_csv(temp_file.name, data, headers)

        mock_post.side_effect = requests.exceptions.ConnectionError("Connection refused")

        with self.assertRaises(requests.exceptions.ConnectionError):
            post_payload_to_ingest_service("http://test-upload", temp_file.name, max_retries=2, initial_backoff=1)

        self.assertEqual(mock_post.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)

        os.remove(temp_file.name)

    @patch.dict(os.environ, {"INSIGHTS_USER": "12345", "INSIGHTS_PASSWORD": "54321"})
    @patch("nise.report.requests.post")
    def test_post_payload_to_ingest_service_non_retryable_request_exception(self, mock_post):
        """Test that non-ConnectionError RequestException is not retried."""
        import requests

        temp_file = NamedTemporaryFile(mode="w", delete=False)
        headers = ["col1", "col2"]
        data = [{"col1": "r1c1", "col2": "r1c2"}, {"col1": "r2c1", "col2": "r2c2"}]
        _write_csv(temp_file.name, data, headers)

        mock_post.side_effect = requests.exceptions.HTTPError("400 Bad Request")

        with self.assertRaises(requests.exceptions.RequestException):
            post_payload_to_ingest_service("http://test-upload", temp_file.name, max_retries=3)

        self.assertEqual(mock_post.call_count, 1)

        os.remove(temp_file.name)

    @patch.dict(os.environ, {"INSIGHTS_USER": "12345", "INSIGHTS_PASSWORD": "54321"})
    @patch("nise.report.requests.post")
    def test_post_payload_to_ingest_service_unknown_filesize(self, mock_post):
        """Test that filesize is 'unknown' when local_path is not a valid file."""
        mock_response = type("MockResponse", (), {"status_code": 202})()
        mock_post.return_value = mock_response

        non_existent_path = "/tmp/non_existent_file_12345.tar.gz"

        with patch("nise.report.LOG") as mock_log:
            with patch("builtins.open", create=True) as mock_open:
                mock_open.return_value.__enter__ = lambda s: s
                mock_open.return_value.__exit__ = lambda s, *args: None
                mock_open.return_value.read = lambda: b"test data"

                post_payload_to_ingest_service("http://test-upload", non_existent_path)

                log_calls = [str(call) for call in mock_log.info.call_args_list]
                self.assertTrue(any("unknown" in call for call in log_calls))

    def test_defaulting_currency(self):
        """Test that if no currency is provide in options or static it defaults to USD."""
        currency = None
        static_currency = None
        updated_currency = default_currency(currency, static_currency)
        self.assertEqual(updated_currency, "USD")

    def test_defaulting_to_static_currency(self):
        """Test that if no currency is provide in options it defaults to static."""
        currency = None
        static_currency = "NOK"
        updated_currency = default_currency(currency, static_currency)
        self.assertEqual(updated_currency, "NOK")

    def test_currency_option(self):
        """Test that if currency is provide in options it sets to that."""
        currency = "AUD"
        static_currency = "NOK"
        updated_currency = default_currency(currency, static_currency)
        self.assertEqual(updated_currency, "AUD")

    def test_create_temporary_copy_relative_dir(self):
        """Test that a relative temp_dir_name resolves under the system tempdir."""
        source = NamedTemporaryFile(mode="w", delete=False)
        source.write("data")
        source.close()
        self.addCleanup(os.remove, source.name)

        rel_dir = f"nise_test_{os.getpid()}"
        expected_dir = os.path.join(gettempdir(), rel_dir)
        self.addCleanup(shutil.rmtree, expected_dir, ignore_errors=True)

        temp_path = create_temporary_copy(source.name, "copy.txt", rel_dir)

        self.assertEqual(temp_path, os.path.join(expected_dir, "copy.txt"))
        self.assertTrue(os.path.isfile(temp_path))

    def test_create_temporary_copy_absolute_existing_dir(self):
        """Test that an absolute, existing dir is used as-is."""
        source = NamedTemporaryFile(mode="w", delete=False)
        source.write("data")
        source.close()
        self.addCleanup(os.remove, source.name)

        dest_dir = mkdtemp()
        self.addCleanup(shutil.rmtree, dest_dir, ignore_errors=True)

        temp_path = create_temporary_copy(source.name, "copy.txt", dest_dir)

        self.assertEqual(temp_path, os.path.join(dest_dir, "copy.txt"))
        self.assertTrue(os.path.isfile(temp_path))

    def test_create_temporary_copy_absolute_nonexistent_dir(self):
        """Test that an absolute dir that does not exist yet is created (regression)."""
        source = NamedTemporaryFile(mode="w", delete=False)
        source.write("data")
        source.close()
        self.addCleanup(os.remove, source.name)

        parent = mkdtemp()
        self.addCleanup(shutil.rmtree, parent, ignore_errors=True)
        dest_dir = os.path.join(parent, "does", "not", "exist")

        temp_path = create_temporary_copy(source.name, "copy.txt", dest_dir)

        self.assertEqual(temp_path, os.path.join(dest_dir, "copy.txt"))
        self.assertTrue(os.path.isfile(temp_path))


class AWSReportTestCase(TestCase):
    """
    TestCase class for AWS report functions.
    """

    def test_aws_create_report_no_s3(self):
        """Test the aws report creation method no s3."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        aws_create_report(
            {"start_date": yesterday, "end_date": now, "aws_report_name": "cur_report", "write_monthly": True}
        )

        month_output_file_name = "{}-{}-{}".format(calendar.month_name[now.month], now.year, "cur_report")
        expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"
        self.assertTrue(os.path.isfile(expected_month_output_file))
        os.remove(expected_month_output_file)

    @patch("nise.report.upload_to_s3")
    def test_aws_create_report_with_s3(self, mock_upload_to_s3):
        """Test the aws report creation method with s3."""
        mock_upload_to_s3.return_value = None
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        options = {
            "start_date": yesterday,
            "end_date": now,
            "aws_bucket_name": "my_bucket",
            "aws_report_name": "cur_report",
            "write_monthly": True,
        }
        fix_dates(options, "aws")
        aws_create_report(options)
        month_output_file_name = "{}-{}-{}".format(calendar.month_name[now.month], now.year, "cur_report")
        expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"
        self.assertTrue(os.path.isfile(expected_month_output_file))
        os.remove(expected_month_output_file)

    def test_aws_create_report_with_local_dir(self):
        """Test the aws report creation method with local directory."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        local_bucket_path = mkdtemp()
        options = {
            "start_date": yesterday,
            "end_date": now,
            "aws_bucket_name": local_bucket_path,
            "aws_report_name": "cur_report",
            "write_monthly": True,
        }
        fix_dates(options, "aws")
        aws_create_report(options)
        month_output_file_name = "{}-{}-{}".format(calendar.month_name[now.month], now.year, "cur_report")
        expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"
        self.assertTrue(os.path.isfile(expected_month_output_file))
        os.remove(expected_month_output_file)
        shutil.rmtree(local_bucket_path)

    def test_aws_create_report_with_local_dir_report_prefix(self):
        """Test the aws report creation method with local directory and a report prefix."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        local_bucket_path = mkdtemp()
        options = {
            "start_date": yesterday,
            "end_date": now,
            "aws_bucket_name": local_bucket_path,
            "aws_report_name": "cur_report",
            "aws_prefix_name": "my_prefix",
            "write_monthly": True,
        }
        fix_dates(options, "aws")
        aws_create_report(options)
        month_output_file_name = "{}-{}-{}".format(calendar.month_name[now.month], now.year, "cur_report")
        expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"
        self.assertTrue(os.path.isfile(expected_month_output_file))
        os.remove(expected_month_output_file)
        shutil.rmtree(local_bucket_path)

    def test_aws_create_report_finalize_report_copy(self):
        """Test that an aws finalized copy of a report file has an invoice id."""

        start_date = datetime.datetime.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end_date = datetime.datetime.now().replace(day=5, hour=0, minute=0, second=0, microsecond=0)
        aws_create_report(
            {
                "start_date": start_date,
                "end_date": end_date,
                "aws_report_name": "cur_report",
                "aws_finalize_report": "copy",
                "write_monthly": True,
            }
        )
        month_output_file_name = "{}-{}-{}".format(calendar.month_name[start_date.month], start_date.year, "cur_report")
        finalized_file_name = f"{month_output_file_name}-finalized"
        expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"
        expected_finalized_file = f"{os.getcwd()}/{finalized_file_name}.csv"
        self.assertTrue(os.path.isfile(expected_month_output_file))
        self.assertTrue(os.path.isfile(expected_finalized_file))
        with open(expected_month_output_file) as f:
            reader = csv.DictReader(f)
            row = next(reader)
            self.assertEqual(row["bill/InvoiceId"], "")

        with open(expected_finalized_file) as f:
            reader = csv.DictReader(f)
            row = next(reader)
            self.assertNotEqual(row["bill/InvoiceId"], "")

        os.remove(expected_month_output_file)
        os.remove(expected_finalized_file)

    def test_aws_create_report_finalize_report_overwrite(self):
        """Test that an aws report file has an invoice id."""
        start_date = datetime.datetime.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end_date = datetime.datetime.now().replace(day=5, hour=0, minute=0, second=0, microsecond=0)
        aws_create_report(
            {
                "start_date": start_date,
                "end_date": end_date,
                "aws_report_name": "cur_report",
                "aws_finalize_report": "overwrite",
                "write_monthly": True,
            }
        )

        month_output_file_name = "{}-{}-{}".format(calendar.month_name[start_date.month], start_date.year, "cur_report")
        expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"
        self.assertTrue(os.path.isfile(expected_month_output_file))

        with open(expected_month_output_file) as f:
            reader = csv.DictReader(f)
            row = next(reader)
            self.assertNotEqual(row["bill/InvoiceId"], "")

        os.remove(expected_month_output_file)

    def test_aws_create_report_with_local_dir_static_generation(self):
        """Test the aws report creation method with local directory and static generation."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        local_bucket_path = mkdtemp()

        static_aws_data = {
            "generators": [
                {
                    "EC2Generator": {
                        "start_date": str(yesterday.date()),
                        "end_date": str(now.date()),
                        "processor_arch": "32-bit",
                        "resource_id": 55555555,
                        "product_sku": "VEAJHRNKTJZQ",
                        "region": "us-east-1a",
                        "tags": {"resourceTags/user:environment": "dev", "resourceTags/user:version": "alpha"},
                        "instance_type": {
                            "inst_type": "m5.large",
                            "vcpu": 2,
                            "memory": "8 GiB",
                            "storage": "EBS Only",
                            "family": "General Purpose",
                            "cost": 1.0,
                            "rate": 0.5,
                            "saving": 0.25,
                        },
                    }
                },
                {
                    "S3Generator": {
                        "start_date": str(yesterday.date()),
                        "end_date": str(now.date()),
                        "product_sku": "VEAJHRNAAAAA",
                        "amount": 10,
                        "rate": 3,
                    }
                },
                {
                    "EBSGenerator": {
                        "start_date": str(yesterday.date()),
                        "end_date": str(now.date()),
                        "product_sku": "VEAJHRNBBBBB",
                        "amount": 10,
                        "rate": 3,
                        "resource_id": 12345678,
                    }
                },
                {
                    "DataTransferGenerator": {
                        "start_date": str(yesterday.date()),
                        "end_date": str(now.date()),
                        "product_sku": "VEAJHRNCCCCC",
                        "amount": 10,
                        "rate": 3,
                    }
                },
            ],
            "accounts": {"payer": 9999999999999, "user": [9999999999999]},
        }
        options = {
            "start_date": yesterday,
            "end_date": now,
            "aws_bucket_name": local_bucket_path,
            "aws_report_name": "cur_report",
            "static_report_data": static_aws_data,
            "write_monthly": True,
        }
        fix_dates(options, "aws")
        aws_create_report(options)
        month_output_file_name = "{}-{}-{}".format(calendar.month_name[now.month], now.year, "cur_report")
        expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"
        self.assertTrue(os.path.isfile(expected_month_output_file))
        os.remove(expected_month_output_file)
        shutil.rmtree(local_bucket_path)

    def test_aws_create_report_with_local_dir_static_generation_dates(self):
        """Test the aws report creation method with local directory and static generation with dates."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        local_bucket_path = mkdtemp()

        static_aws_data = {
            "generators": [{"EC2Generator": {"start_date": str(yesterday), "end_date": str(now)}}],
            "accounts": {"payer": 9999999999999, "user": [9999999999999]},
        }
        options = {
            "start_date": yesterday,
            "end_date": now,
            "aws_bucket_name": local_bucket_path,
            "aws_report_name": "cur_report",
            "static_report_data": static_aws_data,
            "write_monthly": True,
        }
        fix_dates(options, "aws")
        aws_create_report(options)
        month_output_file_name = f"{calendar.month_name[now.month]}-{now.year}-cur_report"
        expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"
        self.assertTrue(os.path.isfile(expected_month_output_file))
        os.remove(expected_month_output_file)
        shutil.rmtree(local_bucket_path)

    def test_aws_create_report_without_write_monthly(self):
        """Test that monthly file is not created by default."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        aws_create_report({"start_date": yesterday, "end_date": now, "aws_report_name": "cur_report"})

        month_output_file_name = "{}-{}-{}".format(calendar.month_name[now.month], now.year, "cur_report")
        expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"
        self.assertFalse(os.path.isfile(expected_month_output_file))

    def test_aws_create_report_with_local_dir_static_generation_multi_file(self):
        """Test the aws report creation method with local directory and static generation in multiple files."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        local_bucket_path = mkdtemp()

        static_aws_data = {
            "generators": [
                {
                    "EC2Generator": {
                        "start_date": str(yesterday.date()),
                        "end_date": str(now.date()),
                        "processor_arch": "32-bit",
                        "resource_id": 55555555,
                        "product_sku": "VEAJHRNKTJZQ",
                        "region": "us-east-1a",
                        "tags": {"resourceTags/user:environment": "dev", "resourceTags/user:version": "alpha"},
                        "instance_type": {
                            "inst_type": "m5.large",
                            "vcpu": 2,
                            "memory": "8 GiB",
                            "storage": "EBS Only",
                            "family": "General Purpose",
                            "cost": 1.0,
                            "rate": 0.5,
                            "saving": 0.25,
                        },
                    }
                },
                {
                    "S3Generator": {
                        "start_date": str(yesterday.date()),
                        "end_date": str(now.date()),
                        "product_sku": "VEAJHRNAAAAA",
                        "amount": 10,
                        "rate": 3,
                    }
                },
                {
                    "EBSGenerator": {
                        "start_date": str(yesterday.date()),
                        "end_date": str(now.date()),
                        "product_sku": "VEAJHRNBBBBB",
                        "amount": 10,
                        "rate": 3,
                        "resource_id": 12345678,
                    }
                },
                {
                    "DataTransferGenerator": {
                        "start_date": str(yesterday.date()),
                        "end_date": str(now.date()),
                        "product_sku": "VEAJHRNCCCCC",
                        "amount": 10,
                        "rate": 3,
                    }
                },
            ],
            "accounts": {"payer": 9999999999999, "user": [9999999999999]},
        }
        options = {
            "start_date": yesterday,
            "end_date": now,
            "aws_bucket_name": local_bucket_path,
            "aws_report_name": "cur_report",
            "static_report_data": static_aws_data,
            "row_limit": 20,
            "write_monthly": True,
        }
        fix_dates(options, "aws")
        aws_create_report(options)
        month_output_file_name = f"{calendar.month_name[now.month]}-{now.year}-cur_report"
        expected_month_output_file_1 = f"{os.path.join(os.getcwd(), month_output_file_name)}-1"
        expected_month_output_file_2 = f"{os.path.join(os.getcwd(), month_output_file_name)}-2"

        if now.day == 1:
            # First of the month will have numbered files for the previous month but not the current month
            expected_month_output_file_1 = f"{os.path.join(os.getcwd(), month_output_file_name)}"
            expected_month_output_file_2 = os.path.join(
                os.getcwd(), f"{calendar.month_name[yesterday.month]}-{yesterday.year}-cur_report-1"
            )

        self.assertTrue(os.path.isfile(f"{expected_month_output_file_1}.csv"))
        self.assertTrue(os.path.isfile(f"{expected_month_output_file_2}.csv"))

        # cleanup any leftover files
        regex = re.compile(month_output_file_name)
        for _, _, files in os.walk("."):
            for fname in files:
                if regex.match(fname):
                    os.remove(fname)
        shutil.rmtree(local_bucket_path)


class AWSMarketplaceReportTestCase(TestCase):
    """
    TestCase class for AWS Marketplace report functions.
    """

    def test_aws_marketplace_create_report_no_s3(self):
        """Test the aws-marketplace report creation method no s3."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        aws_create_marketplace_report(
            {"start_date": yesterday, "end_date": now, "aws_report_name": "cur_report", "write_monthly": True}
        )
        month_output_file_name = "{}-{}-{}-{}".format(
            calendar.month_name[now.month], now.year, "cur_report", "marketplace"
        )
        expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"

        self.assertTrue(os.path.isfile(expected_month_output_file))
        os.remove(expected_month_output_file)

    @patch("nise.report.upload_to_s3")
    def test_aws_marketplace_create_report_with_s3(self, mock_upload_to_s3):
        """Test the aws-marketplace report creation method with s3."""
        mock_upload_to_s3.return_value = None
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        options = {
            "start_date": yesterday,
            "end_date": now,
            "aws_bucket_name": "my_bucket",
            "aws_report_name": "cur_report",
            "write_monthly": True,
        }
        aws_create_marketplace_report(options)
        month_output_file_name = "{}-{}-{}-{}".format(
            calendar.month_name[now.month], now.year, "cur_report", "marketplace"
        )
        expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"

        self.assertTrue(os.path.isfile(expected_month_output_file))
        os.remove(expected_month_output_file)

    def test_aws_marketplace_create_report_with_local_dir(self):
        """Test the aws-marketplace report creation method with local directory."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        local_bucket_path = mkdtemp()
        options = {
            "start_date": yesterday,
            "end_date": now,
            "aws_bucket_name": local_bucket_path,
            "aws_report_name": "cur_report",
            "write_monthly": True,
        }
        aws_create_marketplace_report(options)
        month_output_file_name = "{}-{}-{}-{}".format(
            calendar.month_name[now.month], now.year, "cur_report", "marketplace"
        )
        expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"

        self.assertTrue(os.path.isfile(expected_month_output_file))
        os.remove(expected_month_output_file)
        shutil.rmtree(local_bucket_path)

    def test_aws_marketplace_create_report_with_local_dir_report_prefix(self):
        """Test the aws-marketplace report creation method with local directory and a report prefix."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        local_bucket_path = mkdtemp()
        options = {
            "start_date": yesterday,
            "end_date": now,
            "aws_bucket_name": local_bucket_path,
            "aws_report_name": "cur_report",
            "aws_prefix_name": "my_prefix",
            "write_monthly": True,
        }
        aws_create_marketplace_report(options)
        month_output_file_name = "{}-{}-{}-{}".format(
            calendar.month_name[now.month], now.year, "cur_report", "marketplace"
        )
        expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"
        self.assertTrue(os.path.isfile(expected_month_output_file))
        os.remove(expected_month_output_file)
        shutil.rmtree(local_bucket_path)

    def test_aws_marketplace_create_report_finalize_report_overwrite(self):
        """Test that an aws report file has an invoice id."""
        start_date = datetime.datetime.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end_date = datetime.datetime.now().replace(day=5, hour=0, minute=0, second=0, microsecond=0)
        aws_create_marketplace_report(
            {
                "start_date": start_date,
                "end_date": end_date,
                "aws_report_name": "cur_report",
                "aws_finalize_report": "overwrite",
                "write_monthly": True,
            }
        )

        month_output_file_name = "{}-{}-{}".format(calendar.month_name[start_date.month], start_date.year, "cur_report")
        expected_month_output_file = "{}/{}-{}.csv".format(os.getcwd(), month_output_file_name, "marketplace")
        self.assertTrue(os.path.isfile(expected_month_output_file))

        with open(expected_month_output_file) as f:
            reader = csv.DictReader(f)
            row = next(reader)
            self.assertNotEqual(row["bill/InvoiceId"], "")

        os.remove(expected_month_output_file)

    def test_aws_marketplace_create_report_without_write_monthly(self):
        """Test that monthly file is not created by default."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        aws_create_marketplace_report({"start_date": yesterday, "end_date": now, "aws_report_name": "cur_report"})

        month_output_file_name = "{}-{}-{}-{}".format(
            calendar.month_name[now.month], now.year, "cur_report", "marketplace"
        )
        expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"
        self.assertFalse(os.path.isfile(expected_month_output_file))


class OCPReportTestCase(TestCase):
    """
    TestCase class for OCP report functions.
    """

    def test_ocp_create_report(self):
        """Test the ocp report creation method."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        cluster_id = "11112222"
        options = {
            "start_date": yesterday,
            "end_date": now,
            "ocp_cluster_id": cluster_id,
            "write_monthly": True,
            "ros_ocp_info": True,
        }
        fix_dates(options, "ocp")
        ocp_create_report(options)
        for report_type in OCP_REPORT_TYPE_TO_COLS.keys():
            month_output_file_name = f"{calendar.month_name[now.month]}-{now.year}-{cluster_id}-{report_type}"
            expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"
            self.assertTrue(os.path.isfile(expected_month_output_file))
            os.remove(expected_month_output_file)

    def test_ocp_create_report_ros_only(self):
        """Test the ocp report creation with ros_only flag - should create ONLY ROS reports."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        cluster_id = "11112222"
        options = {
            "start_date": yesterday,
            "end_date": now,
            "ocp_cluster_id": cluster_id,
            "write_monthly": True,
            "ros_only": True,
        }
        fix_dates(options, "ocp")
        ocp_create_report(options)

        # Verify ONLY ROS reports were created
        ros_report_types = [OCP_ROS_USAGE, OCP_ROS_NAMESPACE_USAGE]

        for report_type in ros_report_types:
            month_output_file_name = f"{calendar.month_name[now.month]}-{now.year}-{cluster_id}-{report_type}"
            expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"
            self.assertTrue(os.path.isfile(expected_month_output_file), f"Expected ROS report {report_type} to exist")
            os.remove(expected_month_output_file)

        # Verify standard reports were NOT created
        standard_report_types = [
            OCP_POD_USAGE,
            OCP_STORAGE_USAGE,
            OCP_NODE_LABEL,
            OCP_NAMESPACE_LABEL,
            OCP_VM_USAGE,
            OCP_GPU_USAGE,
        ]

        for report_type in standard_report_types:
            month_output_file_name = f"{calendar.month_name[now.month]}-{now.year}-{cluster_id}-{report_type}"
            expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"
            self.assertFalse(
                os.path.isfile(expected_month_output_file),
                f"Standard report {report_type} should NOT exist with ros_only=True",
            )

    def test_ocp_create_report_ros_ocp_constant_data_generation(self):
        """Test the ocp report creation method with constant_values_ros_ocp enabled."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        cluster_id = "11112222"
        options = {
            "start_date": yesterday,
            "end_date": now,
            "ocp_cluster_id": cluster_id,
            "write_monthly": True,
            "ros_ocp_info": True,
            "constant_values_ros_ocp": True,
        }
        fix_dates(options, "ocp")
        ocp_create_report(options)
        for report_type in OCP_REPORT_TYPE_TO_COLS.keys():
            month_output_file_name = f"{calendar.month_name[now.month]}-{now.year}-{cluster_id}-{report_type}"
            expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"
            self.assertTrue(os.path.isfile(expected_month_output_file))
            os.remove(expected_month_output_file)

    def test_ocp_create_report_minio_upload(self):
        """Test the ocp report creation method."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        cluster_id = "11112222"
        mock_minio_url = "fake-minio-url"
        options = {
            "start_date": yesterday,
            "end_date": now,
            "ocp_cluster_id": cluster_id,
            "write_monthly": True,
            "ros_ocp_info": True,
            "minio_upload": mock_minio_url,
        }
        fix_dates(options, "ocp")
        with patch("nise.report.post_payload_to_minio") as mock_upload:
            mock_upload.return_value.status_code = 200
            ocp_create_report(options)
        for report_type in OCP_REPORT_TYPE_TO_COLS.keys():
            month_output_file_name = f"{calendar.month_name[now.month]}-{now.year}-{cluster_id}-{report_type}"
            expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"
            self.assertTrue(os.path.isfile(expected_month_output_file))
            os.remove(expected_month_output_file)
        mock_upload.assert_called()
        mock_upload.assert_called_with(mock_minio_url, ANY, ANY)

    def test_ocp_create_report_with_local_dir(self):
        """Test the ocp report creation method with local directory."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        local_insights_upload = mkdtemp()
        cluster_id = "11112222"
        options = {
            "start_date": yesterday,
            "end_date": now,
            "insights_upload": local_insights_upload,
            "ocp_cluster_id": cluster_id,
            "write_monthly": True,
            "ros_ocp_info": True,
        }
        fix_dates(options, "ocp")
        ocp_create_report(options)
        for report_type in OCP_REPORT_TYPE_TO_COLS.keys():
            month_output_file_name = f"{calendar.month_name[now.month]}-{now.year}-{cluster_id}-{report_type}"
            expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"
            self.assertTrue(os.path.isfile(expected_month_output_file))
            os.remove(expected_month_output_file)
        shutil.rmtree(local_insights_upload)

    def test_ocp_create_report_with_local_dir_static_generation(self):
        """Test the ocp report creation method with local directory and static generation."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        local_insights_upload = mkdtemp()
        cluster_id = "11112222"
        static_ocp_data = {
            "generators": [
                {
                    "OCPGenerator": {
                        "start_date": str(yesterday.date()),
                        "end_date": str(now.date()),
                        "nodes": [
                            {
                                "node": None,
                                "node_name": "alpha",
                                "cpu_cores": 2,
                                "memory_gig": 4,
                                "namespaces": {
                                    "namespace_ci": {
                                        "pods": [
                                            {
                                                "pod": None,
                                                "pod_name": "pod_name1",
                                                "cpu_request": 5,
                                                "mem_request_gig": 2,
                                                "cpu_limit": 5,
                                                "mem_limit_gig": 2,
                                                "pod_seconds": 3600,
                                                "cpu_usage": {"1-21-2019": 1, "1-22-2019": 2, "1-23-2019": 4},
                                                "mem_usage_gig": {"1-21-2019": 1, "1-22-2019": 2, "1-23-2019": 4},
                                                "labels": "label_key1:label_value1|label_key2:label_value2",
                                            },
                                            {
                                                "pod": None,
                                                "pod_name": "pod_name2",
                                                "cpu_request": 10,
                                                "mem_request_gig": 4,
                                                "cpu_limit": 10,
                                                "mem_limit_gig": 4,
                                                "labels": "label_key3:label_value3|label_key4:label_value4",
                                            },
                                        ]
                                    }
                                },
                            }
                        ],
                    }
                }
            ]
        }
        options = {
            "start_date": yesterday,
            "end_date": now,
            "insights_upload": local_insights_upload,
            "ocp_cluster_id": cluster_id,
            "static_report_data": static_ocp_data,
            "write_monthly": True,
        }
        fix_dates(options, "ocp")
        ocp_create_report(options)

        for report_type in COST_OCP_REPORT_TYPE_TO_COLS:
            month_output_file_name = f"{calendar.month_name[now.month]}-{now.year}-{cluster_id}-{report_type}"
            expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"
            self.assertTrue(os.path.isfile(expected_month_output_file))
            os.remove(expected_month_output_file)
        shutil.rmtree(local_insights_upload)

    def test_ocp_create_report_with_local_dir_static_generation_with_dates(self):
        """Test the ocp report creation method with local directory and static generation with usage dates."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        local_insights_upload = mkdtemp()
        cluster_id = "11112222"
        static_ocp_data = {
            "generators": [
                {
                    "OCPGenerator": {
                        "start_date": str(yesterday.date()),
                        "end_date": str(now.date()),
                        "nodes": [
                            {
                                "node": None,
                                "node_name": "alpha",
                                "cpu_cores": 2,
                                "memory_gig": 4,
                                "start_date": str(now),
                                "end_date": str(now),
                                "namespaces": {
                                    "namespace_ci": {
                                        "pods": [
                                            {
                                                "pod": None,
                                                "pod_name": "pod_name1",
                                                "cpu_request": 5,
                                                "mem_request_gig": 2,
                                                "cpu_limit": 5,
                                                "mem_limit_gig": 2,
                                                "pod_seconds": 3600,
                                            },
                                            {
                                                "pod": None,
                                                "pod_name": "pod_name2",
                                                "cpu_request": 10,
                                                "mem_request_gig": 4,
                                                "cpu_limit": 10,
                                                "mem_limit_gig": 4,
                                            },
                                        ],
                                        "volumes": [
                                            {
                                                "volume": None,
                                                "volume_name": "pvc-1234",
                                                "storage_class": "gp2",
                                                "volume_request_gig": 20,
                                                "volume_claims": [
                                                    {
                                                        "volume_claim_name": "pod1_data",
                                                        "pod_name": "pod_name1",
                                                        "capacity_gig": 5,
                                                    }
                                                ],
                                            }
                                        ],
                                    }
                                },
                            }
                        ],
                    }
                }
            ]
        }
        options = {
            "start_date": yesterday,
            "end_date": now,
            "insights_upload": local_insights_upload,
            "ocp_cluster_id": cluster_id,
            "static_report_data": static_ocp_data,
            "write_monthly": True,
        }
        fix_dates(options, "ocp")
        ocp_create_report(options)

        for report_type in COST_OCP_REPORT_TYPE_TO_COLS:
            month_output_file_name = f"{calendar.month_name[now.month]}-{now.year}-{cluster_id}-{report_type}"
            expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"
            self.assertTrue(os.path.isfile(expected_month_output_file))
            os.remove(expected_month_output_file)

        shutil.rmtree(local_insights_upload)

    def test_ocp_create_report_manifest_dates_span_all_generators(self):
        """Manifest start/end must be min/max across all generators, not just the last one."""

        now = datetime.datetime(2026, 1, 15, tzinfo=datetime.UTC)
        two_days_ago = now - datetime.timedelta(days=2)
        yesterday = now - datetime.timedelta(days=1)
        local_insights_upload = mkdtemp()
        cluster_id = "11112222"
        pod_spec = {
            "pod": None,
            "pod_name": "pod1",
            "cpu_request": 1,
            "mem_request_gig": 1,
            "cpu_limit": 1,
            "mem_limit_gig": 1,
        }
        static_ocp_data = {
            "generators": [
                {
                    "OCPGenerator": {
                        "start_date": str(two_days_ago.date()),
                        "end_date": str(now.date()),
                        "nodes": [
                            {
                                "node": None,
                                "node_name": "alpha",
                                "cpu_cores": 2,
                                "memory_gig": 4,
                                "namespaces": {"ns_a": {"pods": [pod_spec]}},
                            }
                        ],
                    }
                },
                {
                    "OCPGenerator": {
                        "start_date": str(yesterday.date()),
                        "end_date": str(yesterday.date()),
                        "nodes": [
                            {
                                "node": None,
                                "node_name": "beta",
                                "cpu_cores": 2,
                                "memory_gig": 4,
                                "namespaces": {"ns_b": {"pods": [pod_spec]}},
                            }
                        ],
                    }
                },
            ]
        }
        options = {
            "start_date": two_days_ago,
            "end_date": now,
            "insights_upload": local_insights_upload,
            "ocp_cluster_id": cluster_id,
            "static_report_data": static_ocp_data,
        }
        fix_dates(options, "ocp")
        with patch("nise.report.ocp_generate_manifest", wraps=real_ocp_generate_manifest) as mock_manifest:
            ocp_create_report(options)
        mock_manifest.assert_called_once()
        manifest_values = mock_manifest.call_args[0][0]
        manifest_start = datetime.datetime.fromisoformat(manifest_values["start"])
        manifest_end = datetime.datetime.fromisoformat(manifest_values["end"])

        # Generator 1 spans two_days_ago→now (wider), generator 2 spans yesterday→yesterday (narrower).
        # The manifest must cover the union: two_days_ago → now.
        self.assertEqual(manifest_start, two_days_ago)
        self.assertEqual(manifest_end, now)
        self.assertEqual(manifest_values["date"], manifest_values["start"])

        shutil.rmtree(local_insights_upload)

    def test_ocp_create_report_skips_months_without_generators(self):
        """Months without overlapping generators must not emit files or manifests."""
        january = ("2026-01-30", "2026-01-31")
        march = ("2026-03-02", "2026-03-03")
        april = ("2026-04-02", "2026-04-03")
        cases = (
            ("empty_first_month", [march], [march]),
            ("empty_middle_month", [january, march], [january, march]),
            ("all_months_empty", [april], []),
        )
        for name, generator_dates, expected_dates in cases:
            with self.subTest(name=name), TemporaryDirectory() as local_insights_upload:
                static_ocp_data = {
                    "generators": [
                        {
                            "OCPGenerator": {
                                "start_date": start,
                                "end_date": end,
                                "nodes": [
                                    {
                                        "node": None,
                                        "node_name": f"node{index}",
                                        "cpu_cores": 2,
                                        "memory_gig": 4,
                                        "namespaces": {
                                            f"ns{index}": {
                                                "pods": [
                                                    {
                                                        "pod": None,
                                                        "pod_name": f"pod{index}",
                                                        "cpu_request": 1,
                                                        "mem_request_gig": 1,
                                                        "cpu_limit": 1,
                                                        "mem_limit_gig": 1,
                                                    }
                                                ]
                                            }
                                        },
                                    }
                                ],
                            }
                        }
                        for index, (start, end) in enumerate(generator_dates)
                    ]
                }
                options = {
                    "start_date": datetime.datetime(2026, 1, 29, tzinfo=datetime.UTC),
                    "end_date": datetime.datetime(2026, 3, 4, tzinfo=datetime.UTC),
                    "insights_upload": local_insights_upload,
                    "ocp_cluster_id": "11112222",
                    "static_report_data": static_ocp_data,
                }
                with (
                    patch("nise.report.ocp_generate_manifest", wraps=real_ocp_generate_manifest) as mock_manifest,
                    patch("nise.report._write_csv", wraps=_write_csv) as mock_write_csv,
                ):
                    ocp_create_report(options)

                actual_ranges = [
                    (
                        datetime.datetime.fromisoformat(call.args[0]["start"]),
                        datetime.datetime.fromisoformat(call.args[0]["end"]),
                    )
                    for call in mock_manifest.call_args_list
                ]
                expected_ranges = [
                    (
                        datetime.datetime.fromisoformat(start).replace(tzinfo=datetime.UTC),
                        datetime.datetime.fromisoformat(end).replace(tzinfo=datetime.UTC),
                    )
                    for start, end in expected_dates
                ]
                self.assertEqual(actual_ranges, expected_ranges)
                self.assertEqual(mock_write_csv.call_count, len(expected_dates) * len(COST_OCP_REPORT_TYPE_TO_COLS))

    @patch.dict(os.environ, {"INSIGHTS_USER": "12345", "INSIGHTS_PASSWORD": "54321"})
    @patch("nise.report.requests.post")
    def test_ocp_route_file(self, mock_post):
        """Test that a response is good."""
        insights_user = os.environ.get("INSIGHTS_USER")
        insights_password = os.environ.get("INSIGHTS_PASSWORD")

        temp_file = NamedTemporaryFile(mode="w", delete=False)
        headers = ["col1", "col2"]
        data = [{"col1": "r1c1", "col2": "r1c2"}, {"col1": "r2c1", "col2": "r2c2"}]
        _write_csv(temp_file.name, data, headers)

        insights_upload = "test"

        auth = (insights_user, insights_password)

        mock_post.return_value.status_code = 202
        ocp_route_file(insights_upload, temp_file.name)

        self.assertEqual(mock_post.call_args[1].get("auth"), auth)
        self.assertNotIn("headers", mock_post.call_args[1])

    def test_ocp_create_report_without_write_monthly(self):
        """Test that monthly file is not created by default."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        cluster_id = "11112222"
        options = {"start_date": yesterday, "end_date": now, "ocp_cluster_id": cluster_id, "ros_ocp_info": True}
        fix_dates(options, "ocp")
        ocp_create_report(options)
        for report_type in OCP_REPORT_TYPE_TO_COLS.keys():
            month_output_file_name = f"{calendar.month_name[now.month]}-{now.year}-{cluster_id}-{report_type}"
            expected_month_output_file = f"{os.getcwd()}/{month_output_file_name}.csv"
            self.assertFalse(os.path.isfile(expected_month_output_file))

    def test_ocp_create_report_upload_without_write_monthly(self):
        """Test that uploading without write_monthly keeps source CSVs out of cwd and leaks no temp dirs."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        cluster_id = "11112222"
        mock_minio_url = "fake-minio-url"
        options = {
            "start_date": yesterday,
            "end_date": now,
            "ocp_cluster_id": cluster_id,
            "ros_ocp_info": True,
            "minio_upload": mock_minio_url,
        }
        fix_dates(options, "ocp")

        with (
            patch("nise.report.post_payload_to_minio") as mock_upload,
            patch("nise.report._write_csv", wraps=_write_csv) as mock_write,
            patch("nise.report.create_temporary_copy", wraps=create_temporary_copy) as mock_copy,
        ):
            mock_upload.return_value.status_code = 200
            ocp_create_report(options)

        mock_upload.assert_called_with(mock_minio_url, ANY, ANY)
        self.assertTrue(mock_write.called)
        self.assertTrue(mock_copy.called)
        source_dirs = {os.path.dirname(call.args[0]) for call in mock_write.call_args_list}
        staging_dirs = {call.args[2] for call in mock_copy.call_args_list}
        # Inspect the actual write paths, not cwd after successful cleanup.
        self.assertNotIn(os.getcwd(), source_dirs)
        self.assertTrue(source_dirs.isdisjoint(staging_dirs))
        for temp_dir in source_dirs | staging_dirs:
            self.assertFalse(os.path.exists(temp_dir))

    def test_ocp_create_report_concurrent_uploads(self):
        """Same-cluster uploads without write_monthly keep their CSVs and manifests private."""
        for upload_option in ("insights_upload", "minio_upload"):
            with self.subTest(upload_option=upload_option):
                self._assert_concurrent_uploads(upload_option)

    def _assert_concurrent_uploads(self, upload_option):
        expected_names = {
            f"January-2024-parallel-test-{report_type}-{part}.csv"
            for report_type in OCP_REPORT_TYPE_TO_COLS
            for part in (1, 2)
        }
        markers = ("run-a", "run-b")
        context = get_context("spawn")
        workers = []

        with TemporaryDirectory() as root:
            work_dir = os.path.join(root, "output")
            temp_dir = os.path.join(root, "temp")
            os.mkdir(work_dir)
            os.mkdir(temp_dir)
            for name in expected_names:
                with open(os.path.join(work_dir, name), "w") as file:
                    file.write("existing local file\n")

            try:
                for marker in markers:
                    parent, child = context.Pipe()
                    process = context.Process(
                        target=_run_concurrent_ocp_upload,
                        args=(child, work_dir, temp_dir, marker, upload_option),
                    )
                    try:
                        process.start()
                    finally:
                        child.close()
                    workers.append((process, parent))

                source_dirs = []
                for _, connection in workers:
                    paths = self._receive_upload_phase(connection, "sources_ready")
                    self.assertEqual({os.path.basename(path) for path in paths}, expected_names)
                    directories = {os.path.dirname(path) for path in paths}
                    self.assertEqual(len(directories), 1)
                    source_dir = directories.pop()
                    self.assertEqual(os.path.dirname(source_dir), temp_dir)
                    self.assertTrue(all(os.path.isfile(path) for path in paths))
                    source_dirs.append(source_dir)
                self.assertEqual(len(set(source_dirs)), 2)
                for _, connection in workers:
                    connection.send(None)

                staging_dirs = []
                for _, connection in workers:
                    manifest_path = self._receive_upload_phase(connection, "manifest_ready")
                    self.assertTrue(os.path.isfile(manifest_path))
                    staging_dirs.append(os.path.dirname(manifest_path))
                self.assertEqual(len(set(source_dirs + staging_dirs)), 4)
                for _, connection in workers:
                    connection.send(None)

                assembly_ids = set()
                for marker, (process, connection) in zip(markers, workers):
                    uploads = self._receive_upload_phase(connection, "complete")
                    self._assert_uploaded_archives(uploads, marker, upload_option, len(expected_names))
                    assembly_ids.add(uploads[0][0]["uuid"])
                    process.join(10)
                    self.assertEqual(process.exitcode, 0)
                self.assertEqual(len(assembly_ids), 2)

                self.assertEqual(
                    {file.name: file.read_text() for file in Path(work_dir).iterdir()},
                    dict.fromkeys(expected_names, "existing local file\n"),
                )
                self.assertEqual(os.listdir(temp_dir), [])
            finally:
                for process, connection in workers:
                    if process.is_alive():
                        process.terminate()
                    process.join(10)
                    connection.close()
                    process.close()

    def _receive_upload_phase(self, connection, expected_phase):
        self.assertTrue(connection.poll(60), f"Worker timed out waiting for {expected_phase}")
        phase, payload = connection.recv()
        self.assertEqual(phase, expected_phase, payload)
        return payload

    def _assert_uploaded_archives(self, uploads, marker, upload_option, file_count):
        # Row-limit overflow produces one sibling payload per CSV for both
        # Insights and Minio; each sibling shares the same full manifest.
        self.assertEqual(len(uploads), file_count)
        first_manifest = uploads[0][0]
        references = set(first_manifest["files"]) | set(first_manifest.get("resource_optimization_files", []))
        self.assertEqual(len(references), file_count)
        archived_names = set()
        assembly_hex = first_manifest["uuid"].replace("-", "")
        for idx, (manifest, csv_markers, key) in enumerate(uploads):
            self.assertEqual(manifest, first_manifest)
            self.assertEqual(manifest["cluster_id"], "parallel-test")
            self.assertTrue(set(csv_markers) <= references)
            self.assertTrue(archived_names.isdisjoint(csv_markers))
            self.assertEqual(len(csv_markers), 1)
            if upload_option == "minio_upload":
                self.assertEqual(key, f"{assembly_hex}.2024_01-{idx}.tar.gz")
            else:
                self.assertIsNone(key)
            for name, values in csv_markers.items():
                self.assertTrue(name.startswith(manifest["uuid"]))
                self.assertIn(len(values), (1, 2))
                self.assertEqual(set(values), {marker})
            archived_names.update(csv_markers)
        self.assertEqual(archived_names, references)

    def test_ocp_create_report_with_local_dir_static_generation_multi_file(self):
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        local_insights_upload = mkdtemp()
        cluster_id = "11112222"
        static_ocp_data = {
            "generators": [
                {
                    "OCPGenerator": {
                        "start_date": str(yesterday.date()),
                        "end_date": str(now.date()),
                        "nodes": [
                            {
                                "node": None,
                                "node_name": "alpha",
                                "cpu_cores": 2,
                                "memory_gig": 4,
                                "start_date": str(yesterday.date()),
                                "end_date": str(now.date()),
                                "namespaces": {
                                    "namespace_ci": {
                                        "pods": [
                                            {
                                                "pod": None,
                                                "pod_name": "pod_name1",
                                                "cpu_request": 5,
                                                "mem_request_gig": 2,
                                                "cpu_limit": 5,
                                                "mem_limit_gig": 2,
                                                "pod_seconds": 3600,
                                                "gpus": [
                                                    {"gpu_model": "A100", "gpu_memory_capacity_mib": 40960},
                                                ],
                                            }
                                        ],
                                        "volumes": [
                                            {
                                                "volume": None,
                                                "volume_name": "pvc-1234",
                                                "storage_class": "gp2",
                                                "volume_request_gig": 20,
                                                "volume_claims": [
                                                    {
                                                        "volume_claim_name": "pod1_data",
                                                        "pod_name": "pod_name1",
                                                        "capacity_gig": 5,
                                                    }
                                                ],
                                            }
                                        ],
                                        "virtual_machines": [{"virtual_machine": "test-machine"}],
                                    }
                                },
                            }
                        ],
                    }
                }
            ]
        }
        options = {
            "start_date": yesterday,
            "end_date": now,
            "insights_upload": local_insights_upload,
            "ocp_cluster_id": cluster_id,
            "static_report_data": static_ocp_data,
            "row_limit": 5,
            "write_monthly": True,
        }
        fix_dates(options, "ocp")
        ocp_create_report(options)

        for report_type in COST_OCP_REPORT_TYPE_TO_COLS:
            with self.subTest(report=report_type):
                month_output_file_name = f"{calendar.month_name[now.month]}-{now.year}-{cluster_id}-{report_type}"
                month_output_file_pt_1 = f"{month_output_file_name}-1"
                month_output_file_pt_2 = f"{month_output_file_name}-2"

                if now.day == 1:
                    # First of the month will have numbered files for the previous month but not the current month
                    month_output_file_pt_1 = month_output_file_name
                    month_output_file_pt_2 = (
                        f"{calendar.month_name[yesterday.month]}-{yesterday.year}-{cluster_id}-{report_type}-1"
                    )

                expected_month_output_file_1 = os.path.join(os.getcwd(), month_output_file_pt_1)
                expected_month_output_file_2 = os.path.join(os.getcwd(), month_output_file_pt_2)

                print(f"{report_type}: {expected_month_output_file_1}")
                print(f"{report_type}: {expected_month_output_file_2}")
                self.assertTrue(os.path.isfile(f"{expected_month_output_file_1}.csv"))
                self.assertTrue(os.path.isfile(f"{expected_month_output_file_2}.csv"))

                # cleanup any leftover files
                regex = re.compile(month_output_file_name)
                for _, _, files in os.walk("."):
                    for fname in files:
                        if regex.match(fname):
                            os.remove(fname)

        shutil.rmtree(local_insights_upload)

    def test_ocp_create_report_with_gpu(self):
        """Test OCP GPU report creation."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        cluster_id = "11112222-3333-4444-5555-666677778888"

        gpu_static_data = {
            "generators": [
                {
                    "OCPGenerator": {
                        "start_date": yesterday.isoformat(),
                        "end_date": now.isoformat(),
                        "nodes": [
                            {
                                "node_name": "gpu-test-node",
                                "cpu_cores": 16,
                                "memory_gig": 64,
                                "namespaces": {
                                    "gpu-test-namespace": {
                                        "pods": [
                                            {
                                                "pod_name": "gpu-test-pod",
                                                "cpu_request": 4,
                                                "mem_request_gig": 16,
                                                "cpu_limit": 8,
                                                "mem_limit_gig": 32,
                                                "pod_seconds": 3600,
                                                "gpus": [
                                                    {"gpu_model": "Tesla T4", "gpu_memory_capacity_mib": 15360},
                                                ],
                                            }
                                        ]
                                    }
                                },
                            }
                        ],
                    }
                }
            ]
        }

        options = {
            "start_date": yesterday,
            "end_date": now,
            "ocp_cluster_id": cluster_id,
            "static_report_data": gpu_static_data,
            "write_monthly": True,
        }
        fix_dates(options, "ocp")
        ocp_create_report(options)

        # Check that GPU usage file was created
        month_name = yesterday.strftime("%B")
        year = yesterday.year
        expected_gpu_file = f"{month_name}-{year}-{cluster_id}-ocp_gpu_usage.csv"
        expected_gpu_path = f"{os.getcwd()}/{expected_gpu_file}"

        self.assertTrue(os.path.isfile(expected_gpu_path))

        # Verify the GPU file has correct data
        with open(expected_gpu_path) as f:
            reader = csv.DictReader(f)
            rows = list(reader)
            self.assertGreater(len(rows), 0)
            for row in rows:
                self.assertEqual(row["node"], "gpu-test-node")
                self.assertEqual(row["namespace"], "gpu-test-namespace")
                self.assertEqual(row["pod"], "gpu-test-pod")
                self.assertEqual(row["gpu_model_name"], "Tesla T4")
                self.assertEqual(row["gpu_memory_capacity_mib"], "15360")
                self.assertEqual(row["gpu_vendor_name"], "nvidia_com_gpu")
                self.assertIn("GPU-", row["gpu_uuid"])
                self.assertGreater(float(row["gpu_pod_uptime"]), 0)

        # Clean up
        os.remove(expected_gpu_path)
        # Also remove other OCP files that were created
        for report_type in [
            "ocp_pod_usage",
            "ocp_storage_usage",
            "ocp_node_label",
            "ocp_namespace_label",
            "ocp_vm_usage",
        ]:
            file_path = f"{os.getcwd()}/{month_name}-{year}-{cluster_id}-{report_type}.csv"
            if os.path.isfile(file_path):
                os.remove(file_path)

    @staticmethod
    def _capture_insights_archives(insights_dir):
        """Return a side_effect that saves uploaded Insights archives for inspection."""
        archives = []

        def _capture(_insights_upload, local_path):
            dest = os.path.join(insights_dir, f"payload-{len(archives)}.tar.gz")
            shutil.copy(local_path, dest)
            archives.append(dest)

        return archives, _capture

    @staticmethod
    def _read_archive_members(archive_path):
        """Return sorted member basenames and parsed manifest from a payload archive."""
        with tarfile.open(archive_path, "r:gz") as archive:
            members = [os.path.basename(name.rstrip("/")) for name in archive.getnames() if name.strip("/")]
            manifest_member = next(name for name in archive.getnames() if name.endswith("manifest.json"))
            manifest = json.load(archive.extractfile(manifest_member))
        return sorted(m for m in members if m), manifest

    def test_ocp_bundled_payload_uses_operator_filenames(self):
        """Default Insights packaging should bundle all CSVs with operator-like names."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        yesterday = now - datetime.timedelta(days=1)
        local_insights_upload = mkdtemp()
        cluster_id = "bundle-cluster"
        options = {
            "start_date": yesterday,
            "end_date": now,
            "insights_upload": local_insights_upload,
            "ocp_cluster_id": cluster_id,
        }
        fix_dates(options, "ocp")

        archives, capture = self._capture_insights_archives(local_insights_upload)
        with patch("nise.report.ocp_route_file", side_effect=capture):
            ocp_create_report(options)

        self.assertEqual(len(archives), 1)
        members, manifest = self._read_archive_members(archives[0])
        self.assertIn("manifest.json", members)
        csv_members = [name for name in members if name.endswith(".csv")]
        self.assertEqual(len(csv_members), len(COST_OCP_REPORT_TYPE_TO_COLS))
        self.assertEqual(sorted(manifest["files"]), sorted(csv_members))

        year_month = yesterday.strftime("%Y%m")
        for report_type, prefix in OCP_REPORT_TYPE_FILE_PREFIX.items():
            if report_type not in COST_OCP_REPORT_TYPE_TO_COLS:
                continue
            self.assertTrue(any(prefix in name and year_month in name for name in csv_members))

        shutil.rmtree(local_insights_upload)

    def test_ocp_legacy_payload_uploads_per_csv(self):
        """Legacy Insights packaging should keep one archive per CSV."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        yesterday = now - datetime.timedelta(days=1)
        local_insights_upload = mkdtemp()
        cluster_id = "legacy-cluster"
        options = {
            "start_date": yesterday,
            "end_date": now,
            "insights_upload": local_insights_upload,
            "ocp_cluster_id": cluster_id,
            "legacy_ocp_payload": True,
        }
        fix_dates(options, "ocp")

        archives, capture = self._capture_insights_archives(local_insights_upload)
        with patch("nise.report.ocp_route_file", side_effect=capture):
            ocp_create_report(options)

        self.assertEqual(len(archives), len(COST_OCP_REPORT_TYPE_TO_COLS))
        for archive_path in archives:
            members, manifest = self._read_archive_members(archive_path)
            csv_members = [name for name in members if name.endswith(".csv")]
            self.assertEqual(len(csv_members), 1)
            self.assertEqual(len(manifest["files"]), len(COST_OCP_REPORT_TYPE_TO_COLS))
            self.assertTrue(csv_members[0].endswith(".csv"))
            self.assertIn("_openshift_report.", csv_members[0])

        shutil.rmtree(local_insights_upload)

    def test_ocp_row_limit_split_creates_sibling_payloads(self):
        """Row-limit overflow should upload sibling payloads that share one full manifest."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        yesterday = now - datetime.timedelta(days=1)
        local_insights_upload = mkdtemp()
        cluster_id = "split-cluster"
        static_ocp_data = {
            "generators": [
                {
                    "OCPGenerator": {
                        "start_date": str(yesterday.date()),
                        "end_date": str(now.date()),
                        "nodes": [
                            {
                                "node": None,
                                "node_name": "alpha",
                                "cpu_cores": 2,
                                "memory_gig": 4,
                                "start_date": str(yesterday.date()),
                                "end_date": str(now.date()),
                                "namespaces": {
                                    "namespace_ci": {
                                        "pods": [
                                            {
                                                "pod": None,
                                                "pod_name": "pod_name1",
                                                "cpu_request": 5,
                                                "mem_request_gig": 2,
                                                "cpu_limit": 5,
                                                "mem_limit_gig": 2,
                                                "pod_seconds": 3600,
                                            }
                                        ]
                                    }
                                },
                            }
                        ],
                    }
                }
            ]
        }
        options = {
            "start_date": yesterday,
            "end_date": now,
            "insights_upload": local_insights_upload,
            "ocp_cluster_id": cluster_id,
            "static_report_data": static_ocp_data,
            "row_limit": 5,
        }
        fix_dates(options, "ocp")

        archives, capture = self._capture_insights_archives(local_insights_upload)
        with patch("nise.report.ocp_route_file", side_effect=capture):
            ocp_create_report(options)

        self.assertGreater(len(archives), 1)
        manifests = []
        for archive_path in archives:
            members, manifest = self._read_archive_members(archive_path)
            csv_members = [name for name in members if name.endswith(".csv")]
            self.assertEqual(len(csv_members), 1)
            manifests.append(manifest)
            self.assertGreater(len(manifest["files"]), 1)
            self.assertTrue(any("cm-openshift-" in name for name in manifest["files"]))

        self.assertTrue(all(manifest["uuid"] == manifests[0]["uuid"] for manifest in manifests))
        self.assertTrue(all(manifest["files"] == manifests[0]["files"] for manifest in manifests))

        shutil.rmtree(local_insights_upload)

    def test_ocp_multi_month_archive_bundles_months(self):
        """Multi-month archive mode should package both months into one payload."""
        start = datetime.datetime(2024, 1, 31, tzinfo=datetime.UTC)
        end = datetime.datetime(2024, 2, 1, tzinfo=datetime.UTC)
        local_insights_upload = mkdtemp()
        cluster_id = "multi-month-cluster"
        options = {
            "start_date": start,
            "end_date": end,
            "insights_upload": local_insights_upload,
            "ocp_cluster_id": cluster_id,
            "ocp_multi_month_archive": True,
        }

        archives, capture = self._capture_insights_archives(local_insights_upload)
        with patch("nise.report.ocp_route_file", side_effect=capture):
            ocp_create_report(options)

        self.assertEqual(len(archives), 1)
        members, manifest = self._read_archive_members(archives[0])
        csv_members = [name for name in members if name.endswith(".csv")]
        self.assertTrue(any("202401" in name for name in csv_members))
        self.assertTrue(any("202402" in name for name in csv_members))
        self.assertEqual(manifest["start"][:10], "2024-01-31")
        self.assertEqual(manifest["end"][:10], "2024-02-01")

        shutil.rmtree(local_insights_upload)


class AzureReportTestCase(TestCase):
    """
    TestCase class for Azure report functions.
    """

    def setUp(self):
        """Setup shared variables for AzureReportTestCase."""
        self.MOCK_AZURE_REPORT_FILENAME = f"{os.getcwd()}/costreport_12345678-1234-5678-1234-567812345678.csv"

    @staticmethod
    def mock_generate_azure_filename():
        """Create a fake azure filename."""
        fake_uuid = "12345678-1234-5678-1234-567812345678"
        output_file_name = "{}_{}".format("costreport", fake_uuid)
        local_path = f"{os.getcwd()}/{output_file_name}.csv"
        output_file_name = output_file_name + ".csv"
        return local_path, output_file_name

    def test_generate_azure_filename(self):
        """Test that _generate_azure_filename returns not empty tuple."""
        tup = _generate_azure_filename()
        self.assertIsNotNone(tup[0])
        self.assertIsNotNone(tup[1])

    @patch("nise.report._generate_azure_filename")
    def test_azure_create_report(self, mock_name):
        """Test the azure report creation method."""
        mock_name.side_effect = self.mock_generate_azure_filename
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        options = {"start_date": yesterday, "end_date": now, "write_monthly": True}
        fix_dates(options, "azure")
        azure_create_report(options)
        local_path = self.MOCK_AZURE_REPORT_FILENAME
        self.assertTrue(os.path.isfile(local_path))
        os.remove(local_path)

    @patch("nise.report._generate_azure_filename")
    def test_azure_create_report_with_static_data(self, mock_name):
        """Test the azure report creation method."""
        mock_name.side_effect = self.mock_generate_azure_filename
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        static_azure_data = {
            "generators": [
                {"BandwidthGenerator": {"start_date": str(yesterday.date()), "end_date": str(now.date())}},
                {
                    "SQLGenerator": {  # usage outside current month
                        "start_date": str(yesterday.date() + relativedelta(months=-2)),
                        "end_date": str(now.date() + relativedelta(months=-2)),
                    }
                },
                {
                    "StorageGenerator": {  # usage outside current month
                        "start_date": str(yesterday.date() + relativedelta(months=+2)),
                        "end_date": str(now.date() + relativedelta(months=+2)),
                    }
                },
            ],
            "accounts": {
                "payer": "38f1d748-3ac7-4b7f-a5ae-8b5ff16db82c",
                "user": ["38f1d748-3ac7-4b7f-a5ae-8b5ff16db82c"],
                "subscription_name": "static_subscription_name",
            },
        }
        options = {
            "start_date": yesterday,
            "end_date": now,
            "azure_prefix_name": "cost_report",
            "azure_report_name": "report",
            "azure_container_name": "cost",
            "static_report_data": static_azure_data,
            "write_monthly": True,
        }
        fix_dates(options, "azure")
        azure_create_report(options)
        local_path = self.MOCK_AZURE_REPORT_FILENAME
        self.assertTrue(os.path.isfile(local_path))
        os.remove(local_path)

    @patch("nise.report._generate_azure_filename")
    def test_azure_create_report_with_local_dir(self, mock_name):
        """Test the azure report creation method with local directory."""
        mock_name.side_effect = self.mock_generate_azure_filename
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        local_storage_path = mkdtemp()
        options = {
            "start_date": yesterday,
            "end_date": now,
            "azure_container_name": local_storage_path,
            "azure_report_name": "cur_report",
            "write_monthly": True,
        }
        fix_dates(options, "azure")
        azure_create_report(options)
        expected_month_output_file = self.MOCK_AZURE_REPORT_FILENAME
        self.assertTrue(os.path.isfile(expected_month_output_file))
        os.remove(expected_month_output_file)
        shutil.rmtree(local_storage_path)

    @patch.dict(
        os.environ,
        {
            "AZURE_STORAGE_CONNECTION_STRING": (
                f"DefaultEndpointsProtocol=https;"
                f"AccountName={fake.word()};"
                f"AccountKey={fake.sha256()};"
                f"EndpointSuffix=core.windows.net"
            )
        },
    )
    @patch("nise.report.upload_to_azure_container")
    @patch("nise.report._generate_azure_filename")
    def test_azure_create_report_upload_to_azure(self, mock_name, mock_upload):
        """Test the azure upload is called when environment variable is set."""

        mock_name.side_effect = self.mock_generate_azure_filename
        mock_upload.return_value = True
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        local_storage_path = mkdtemp()
        options = {
            "start_date": yesterday,
            "end_date": now,
            "azure_account_name": fake.word(),
            "azure_prefic_name": "prefix",
            "azure_container_name": local_storage_path,
            "azure_report_name": "cur_report",
            "write_monthly": True,
        }
        fix_dates(options, "azure")
        azure_create_report(options)
        mock_upload.assert_called()
        os.remove(self.MOCK_AZURE_REPORT_FILENAME)

    @patch("nise.report._generate_azure_filename")
    def test_azure_create_report_without_write_monthly(self, mock_name):
        """Test that monthly file is not created by default."""
        mock_name.side_effect = self.mock_generate_azure_filename
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        options = {"start_date": yesterday, "end_date": now}
        fix_dates(options, "azure")
        azure_create_report(options)
        local_path = self.MOCK_AZURE_REPORT_FILENAME
        self.assertFalse(os.path.isfile(local_path))


class GCPReportTestCase(TestCase):
    """
    Tests for GCP report generation.
    """

    def test_gcp_create_report(self):
        """Test the gcp report creation method."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        report_prefix = "test_report"
        options = {"start_date": yesterday, "end_date": now, "gcp_report_prefix": report_prefix, "write_monthly": True}
        fix_dates(options, "gcp")
        gcp_create_report(options)
        output_file_name = f"{report_prefix}.csv"
        expected_output_file_path = f"{os.getcwd()}/{output_file_name}"

        self.assertTrue(os.path.isfile(expected_output_file_path))
        os.remove(expected_output_file_path)

    def test_gcp_create_report_resource_level(self):
        """Test the gcp report creation method."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        report_prefix = "test_report"
        options = {
            "start_date": yesterday,
            "end_date": now,
            "gcp_report_prefix": report_prefix,
            "write_monthly": True,
            "gcp_dataset_name": "gcp-resource-dataset",
            "gcp_resource_level": True,
        }
        fix_dates(options, "gcp")
        gcp_create_report(options)
        output_file_name = f"{report_prefix}.json"
        expected_output_file_path = f"{os.getcwd()}/{output_file_name}"

        self.assertTrue(os.path.isfile(expected_output_file_path))
        os.remove(expected_output_file_path)

    def test_gcp_create_report_with_dataset_name(self):
        """Test the gcp report creation method where a dataset name is included."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        report_prefix = "test_report"
        dataset_name = "test_name"
        options = {
            "start_date": yesterday,
            "end_date": now,
            "currency": "USD",
            "gcp_report_prefix": report_prefix,
            "write_monthly": True,
            "gcp_dataset_name": dataset_name,
        }

        fix_dates(options, "gcp")
        gcp_create_report(options)
        output_file_name = f"{report_prefix}.json"
        expected_output_file_path = f"{os.getcwd()}/{output_file_name}"

        self.assertTrue(os.path.isfile(expected_output_file_path))
        os.remove(expected_output_file_path)

    def test_gcp_create_report_with_dataset_name_no_report_prefix(self):
        """Test the gcp report creation method where a dataset name is included but no report prefix is included."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        dataset_name = "test_name"
        etag = "test_tag"
        options = {
            "start_date": yesterday,
            "end_date": now,
            "currency": "USD",
            "write_monthly": True,
            "gcp_dataset_name": dataset_name,
            "gcp_etag": etag,
        }

        fix_dates(options, "gcp")
        gcp_create_report(options)
        invoice_month = yesterday.strftime("%Y%m")
        scan_start = yesterday.date()
        scan_end = now.date()
        output_file_name = f"{invoice_month}_{etag}_{scan_start}:{scan_end}.json"
        expected_output_file_path = f"{os.getcwd()}/{output_file_name}"
        self.assertTrue(os.path.isfile(expected_output_file_path))
        os.remove(expected_output_file_path)

    @patch("nise.report.uuid4", return_value="25150e4f-bfe5-406b-aaa9-b19f59875420")
    def test_gcp_create_report_no_report_prefix(self, patch_etag):
        """Test the gcp report creation method."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        options = {"start_date": yesterday, "end_date": now, "write_monthly": True}
        fix_dates(options, "gcp")
        gcp_create_report(options)
        invoice_month = yesterday.strftime("%Y%m")
        scan_start = yesterday.date()
        scan_end = now.date()
        expected_file_name = f"{invoice_month}_{patch_etag.return_value}_{scan_start}:{scan_end}.csv"
        expected_output_file_path = f"{os.getcwd()}/{expected_file_name}"
        self.assertTrue(os.path.isfile(expected_output_file_path))
        os.remove(expected_output_file_path)

    @patch("nise.report.copy_to_local_dir")
    @patch("nise.report.upload_to_gcp_storage")
    def test_gcp_route_file_local(self, mock_upload, mock_copy):
        """Test that if bucket_name is a valid directory the file is not uploaded."""

        local_path = fake.file_path()
        remote_path = fake.file_path()

        with TemporaryDirectory() as temp_dir:
            gcp_route_file(temp_dir, local_path, remote_path)
            mock_copy.assert_called()
            mock_upload.assert_not_called()

    @patch("nise.report.copy_to_local_dir")
    @patch("nise.report.upload_to_gcp_storage")
    def test_gcp_route_file_upload(self, mock_upload, mock_copy):
        """Test that if bucket_name is not a valid directory the file is uploaded."""
        bucket = fake.file_path()
        local_path = fake.file_path()
        remote_path = fake.file_path()
        gcp_route_file(bucket, local_path, remote_path)

        mock_copy.assert_not_called()
        mock_upload.assert_called()

    def test_gcp_create_report_without_write_monthly(self):
        """Test that monthly file is not created by default."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        report_prefix = "test_report"
        options = {"start_date": yesterday, "end_date": now, "gcp_report_prefix": report_prefix}
        fix_dates(options, "gcp")
        gcp_create_report(options)
        output_file_name = "{}-{}.csv".format(report_prefix, yesterday.strftime("%Y-%m-%d"))
        expected_output_file_path = f"{os.getcwd()}/{output_file_name}"

        self.assertFalse(os.path.isfile(expected_output_file_path))

    def test_gcp_create_report_without_write_monthly_overlapping_month(self):
        """Test that there are no Exceptions when processing overlapping months dates."""
        now = datetime.datetime(2024, 7, 1, 0, 0)
        yesterday = datetime.datetime(2024, 6, 30, 0, 0)
        report_prefix = "test_report"
        options = {
            "start_date": yesterday,
            "end_date": now,
            "gcp_report_prefix": report_prefix,
            "gcp_bucket_name": "gcp_bucket_name",
        }
        fix_dates(options, "gcp")
        gcp_create_report(options)
        output_file_name = "{}-{}.csv".format(report_prefix, yesterday.strftime("%Y-%m-%d"))
        expected_output_file_path = f"{os.getcwd()}/{output_file_name}"

        self.assertFalse(os.path.isfile(expected_output_file_path))

    def test_gcp_create_report_with_dataset_name_static_data(self):
        """Test the gcp report creation method where a dataset name is included and static data used."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        report_prefix = "test_report"
        dataset_name = "test_name"
        cost = fake.pyint(min_value=10, max_value=1000)
        static_gcp_data = {
            "generators": [
                {
                    "ComputeEngineGenerator": {
                        "start_date": str(yesterday.date()),
                        "end_date": str(now.date()),
                        "cost": cost,
                    }
                },
                {
                    "CloudStorageGenerator": {
                        "start_date": str(yesterday.date()),
                        "end_date": str(now.date()),
                        "cost": cost,
                    }
                },
            ],
            "projects": [
                {
                    "billing_account_id": "example_account_id",
                    "project.name": "billion-force-58425800",
                    "project.id": "example-project-id",
                    "project.labels": "step:chair;year:each",
                    "location.location": "us-central1",
                    "location.country": "US",
                    "location.region": "us-central1",
                    "location.zone": "",
                }
            ],
        }

        options = {
            "start_date": yesterday,
            "end_date": now,
            "gcp_report_prefix": report_prefix,
            "write_monthly": True,
            "gcp_dataset_name": dataset_name,
            "static_report_data": static_gcp_data,
        }
        fix_dates(options, "gcp")
        gcp_create_report(options)
        output_file_name = f"{report_prefix}.json"
        expected_output_file_path = f"{os.getcwd()}/{output_file_name}"

        self.assertTrue(os.path.isfile(expected_output_file_path))
        os.remove(expected_output_file_path)

    def test_gcp_create_report_static_data(self):
        """Test the gcp report creation method where a dataset name is included and static data used."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        report_prefix = "test_report"
        cost = fake.pyint(min_value=10, max_value=1000)
        static_gcp_data = {
            "generators": [
                {
                    "ComputeEngineGenerator": {
                        "start_date": str(yesterday.date()),
                        "end_date": str(now.date()),
                        "cost": cost,
                    }
                },
                {
                    "CloudStorageGenerator": {
                        "start_date": str(yesterday.date()),
                        "end_date": str(now.date()),
                        "cost": cost,
                    }
                },
            ],
            "projects": [
                {
                    "billing_account_id": "example_account_id",
                    "project.name": "billion-force-58425800",
                    "project.id": "example-project-id",
                    "project.labels": "step:chair;year:each",
                    "location.location": "us-central1",
                    "location.country": "US",
                    "location.region": "us-central1",
                    "location.zone": "",
                }
            ],
        }
        options = {
            "start_date": yesterday,
            "end_date": now,
            "gcp_report_prefix": report_prefix,
            "write_monthly": True,
            "static_report_data": static_gcp_data,
        }
        fix_dates(options, "gcp")
        gcp_create_report(options)
        output_file_name = f"{report_prefix}.csv"
        expected_output_file_path = f"{os.getcwd()}/{output_file_name}"

        self.assertTrue(os.path.isfile(expected_output_file_path))
        os.remove(expected_output_file_path)

    def test_write_gcp_file_with_resource_data(self):
        """Test that resource data is created."""
        now = datetime.datetime.now().replace(microsecond=0, second=0, minute=0, hour=0)
        one_day = datetime.timedelta(days=1)
        yesterday = now - one_day
        report_prefix = "test_resource_report"
        data = [{"resource.name": "Baked", "resource.global_name": "Beans"}]
        write_gcp_file(yesterday, now, data, {"gcp_report_prefix": report_prefix, "gcp_resource_level": True})
        output_file_name = "{}-{}.csv".format(report_prefix, yesterday.strftime("%Y-%m-%d"))
        expected_output_file_path = f"{os.getcwd()}/{output_file_name}"

        self.assertFalse(os.path.isfile(expected_output_file_path))
