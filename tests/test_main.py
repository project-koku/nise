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
import argparse
import builtins
import os
from datetime import date
from datetime import datetime
from datetime import timedelta
from datetime import UTC
from itertools import combinations
from unittest import TestCase
from unittest.mock import patch

from nise.__main__ import _load_static_report_data
from nise.__main__ import _validate_provider_inputs
from nise.__main__ import create_parser
from nise.__main__ import length_of_cluster_id
from nise.__main__ import main
from nise.__main__ import run
from nise.__main__ import valid_currency
from nise.__main__ import valid_date
from nise.util import load_yaml


class MockGen:
    def init_config(self, *args, **kwargs):
        return

    def process_template(self, *args, **kwargs):
        return


class CommandLineTestCase(TestCase):
    """
    Base TestCase class, sets up a CLI parser
    """

    @classmethod
    def setUpClass(cls):
        parser = create_parser()
        cls.parser = parser

    def test_valid_date(self):
        """Test valid date."""
        date_obj = date(2018, 1, 2)
        date_str = "2018-01-02"
        out_date = valid_date(date_str)
        self.assertEqual(date_obj, out_date.date())

    @patch("nise.__main__.argparse.ArgumentParser.parse_args")
    def test_with_empty_args(self, mock_args):
        """
        User passes no args, should fail with SystemExit
        """
        with self.assertRaises(SystemExit):
            mock_args.return_value = argparse.Namespace(command=None, log_level=0)
            main()

    def test_main_with_report_args(self):
        """
        Test main returns None with valid args.
        """
        args = ["report", "aws", "--start-date", str(date.today())]
        parsed_args = self.parser.parse_args(args)
        options = vars(parsed_args)
        with patch("nise.__main__.run"):
            with patch.object(builtins, "vars") as mock_options:
                with patch("nise.__main__.argparse.ArgumentParser.parse_args") as mock_args:
                    mock_args.return_value = parsed_args
                    mock_options.return_value = options
                    self.assertIsNone(main())

    def test_invalid_start(self):
        """
        Test where user passes an invalid date format.
        """
        with self.assertRaises(SystemExit):
            self.parser.parse_args(["report", "ocp", "--start-date", "foo"])

    def test_invalid_currency(self):
        """
        Test where user passes an invalid currency.
        """
        with self.assertRaises(SystemExit):
            self.parser.parse_args(["-c", "JPY", "report", "ocp", "--start-date", str(date.today())])

    def test_valid_currency(self):
        """
        Test where user passes an valid currency.
        """
        test_currency = "jpy"
        out_currency = valid_currency(test_currency)
        self.assertEqual(test_currency.upper(), out_currency)

    def test_length_of_cluster_id_valid(self):
        """
        Test length_of_cluster_id with valid cluster ID (under 50 characters).
        """
        test_cluster_id = "my-cluster-123"
        result = length_of_cluster_id(test_cluster_id)
        self.assertEqual(test_cluster_id, result)

    def test_length_of_cluster_id_valid_edge_case(self):
        """
        Test length_of_cluster_id with exactly 50 characters (edge case).
        """
        test_cluster_id = "a" * 50  # exactly 50 characters
        result = length_of_cluster_id(test_cluster_id)
        self.assertEqual(test_cluster_id, result)

    def test_length_of_cluster_id_invalid(self):
        """
        Test length_of_cluster_id with invalid cluster ID (over 50 characters).
        """
        test_cluster_id = "a" * 51  # 51 characters, should be invalid
        with self.assertRaises(argparse.ArgumentTypeError):
            length_of_cluster_id(test_cluster_id)

    def test_valid_s3_no_input(self):
        """
        Test where user passes no s3 argument combination.
        """
        args = ["report", "aws", "--start-date", str(date.today())]
        options = vars(self.parser.parse_args(args))
        self.assertTrue(_validate_provider_inputs(self.parser, options))

    def test_valid_s3_both_inputs(self):
        """
        Test where user passes a valid s3 argument combination.
        """
        args = [
            "report",
            "aws",
            "--start-date",
            str(date.today()),
            "--aws-s3-bucket-name",
            "mybucket",
            "--aws-s3-report-name",
            "cur",
        ]
        options = vars(self.parser.parse_args(args))
        self.assertTrue(_validate_provider_inputs(self.parser, options))

    def test_valid_azure_no_input(self):
        """
        Test where user passes no s3 argument combination.
        """
        args = ["report", "azure", "--start-date", str(date.today())]
        options = vars(self.parser.parse_args(args))
        self.assertTrue(_validate_provider_inputs(self.parser, options))

    def test_valid_azure_inputs(self):
        """
        Test where user passes a valid s3 argument combination.
        """
        args = [
            "report",
            "azure",
            "--start-date",
            str(date.today()),
            "--azure-container-name",
            "storage",
            "--azure-report-name",
            "report",
            "--azure-report-prefix",
            "value",
            "--azure-account-name",
            "account",
        ]
        options = vars(self.parser.parse_args(args))
        valid = _validate_provider_inputs(self.parser, options)
        self.assertTrue(valid)

    def test_invalid_s3_inputs(self):
        """
        Test where user passes an invalid s3 argument combination.
        """
        with self.assertRaises(SystemExit):
            args = ["report", "aws", "--start-date", str(date.today()), "--aws-s3-bucket-name", "mybucket"]
            options = vars(self.parser.parse_args(args))
            _validate_provider_inputs(self.parser, options)

    def test_invalid_aws_inputs(self):
        """
        Test where user passes an invalid aws argument combination.
        """
        with self.assertRaises(SystemExit):
            args = ["report", "aws", "--start-date", str(date.today()), "--ocp-cluster-id", "123"]
            self.parser.parse_args(args)
        with self.assertRaises(SystemExit):
            args = ["report", "aws", "--start-date", str(date.today()), "--azure-container-name", "123"]
            self.parser.parse_args(args)
        with self.assertRaises(SystemExit):
            args = ["report", "aws", "--start-date", str(date.today()), "--gcp-report-prefix", "gcp-report"]
            self.parser.parse_args(args)

    def test_invalid_aws_marketplace_inputs(self):
        """
        Test where user passes an invalid aws-marketplace argument combination.
        """
        with self.assertRaises(SystemExit):
            args = ["report", "aws-marketplace", "--start-date", str(date.today()), "--ocp-cluster-id", "123"]
            self.parser.parse_args(args)
        with self.assertRaises(SystemExit):
            args = ["report", "aws-marketplace", "--start-date", str(date.today()), "--azure-container-name", "123"]
            self.parser.parse_args(args)
        with self.assertRaises(SystemExit):
            args = [
                "report",
                "aws-marketplace",
                "--start-date",
                str(date.today()),
                "--gcp-report-prefix",
                "gcp-report",
            ]
            self.parser.parse_args(args)

    def test_invalid_azure_inputs(self):
        """
        Test where user passes an invalid azure argument combination.
        """
        with self.assertRaises(SystemExit):
            args = ["report", "azure", "--start-date", str(date.today()), "--azure-report-name", "report"]
            options = vars(self.parser.parse_args(args))
            _validate_provider_inputs(self.parser, options)
        with self.assertRaises(SystemExit):
            args = ["report", "azure", "--start-date", str(date.today()), "--aws-s3-bucket-name", "mybucket"]
            self.parser.parse_args(args)
        with self.assertRaises(SystemExit):
            args = ["report", "azure", "--start-date", str(date.today()), "--ocp-cluster-id", "123"]
            self.parser.parse_args(args)
        with self.assertRaises(SystemExit):
            args = ["report", "azure", "--start-date", str(date.today()), "--gcp-report-prefix", "gcp-report"]
            self.parser.parse_args(args)

    def test_invalid_ocp_inputs(self):
        """
        Test where user passes an invalid ocp argument combination.
        """
        with self.assertRaises(SystemExit):
            args = ["report", "ocp", "--start-date", str(date.today()), "--aws-s3-bucket-name", "mybucket"]
            self.parser.parse_args(args)
        with self.assertRaises(SystemExit):
            args = ["report", "ocp", "--start-date", str(date.today()), "--azure-report-name", "report"]
            self.parser.parse_args(args)
        with self.assertRaises(SystemExit):
            args = ["report", "ocp", "--start-date", str(date.today()), "--gcp-report-prefix", "gcp-report"]
            self.parser.parse_args(args)

    def test_ocp_inputs_insights_upload_env_vars(self):
        """
        Test where user passes an invalid ocp argument combination.
        """
        test_table = [
            {"INSIGHTS_ACCOUNT_ID": "12345", "INSIGHTS_ORG_ID": "54321"},
            {"INSIGHTS_USER": "12345", "INSIGHTS_PASSWORD": "54321"},
        ]
        for test in test_table:
            with self.subTest(test=test), patch.dict(os.environ, test):
                args = [
                    "report",
                    "ocp",
                    "--start-date",
                    str(date.today()),
                    "--insights-upload",
                    "true",
                    "--ocp-cluster-id",
                    "123",
                ]
                options = vars(self.parser.parse_args(args))
                is_valid, _ = _validate_provider_inputs(self.parser, options)
                self.assertTrue(is_valid)

    def test_ocp_inputs_minio_upload_env_vars(self):
        """
        Test where user passes an invalid ocp argument combination.
        """
        env = {"S3_ACCESS_KEY": "12345", "S3_SECRET_KEY": "54321", "S3_BUCKET_NAME": "12345"}
        with patch.dict(os.environ, env):
            args = [
                "report",
                "ocp",
                "--start-date",
                str(date.today()),
                "--minio-upload",
                "true",
                "--ocp-cluster-id",
                "123",
            ]
            options = vars(self.parser.parse_args(args))
            is_valid, _ = _validate_provider_inputs(self.parser, options)
            self.assertTrue(is_valid)

    def test_ocp_inputs_insights_minio_upload_no_envs(self):
        """
        Test where user passes an invalid ocp argument combination.
        """
        test_table = ["--insights-upload", "--minio-upload"]
        for test in test_table:
            with self.subTest(test=test), self.assertRaises(SystemExit):
                args = [
                    "report",
                    "ocp",
                    "--start-date",
                    str(date.today()),
                    test,
                    "true",
                    "--ocp-cluster-id",
                    "123",
                ]
                options = vars(self.parser.parse_args(args))
                _validate_provider_inputs(self.parser, options)

    def test_ocp_inputs_minio_upload_some_envs(self):
        """
        Test where user passes an invalid ocp argument combination.
        """
        test_table = [{"S3_ACCESS_KEY": "12345"}, {"S3_SECRET_KEY": "54321"}, {"S3_BUCKET_NAME": "12345"}]
        for test in combinations(test_table, 2):
            envs = {k: v for d in test for k, v in d.items()}
            with patch.dict(os.environ, envs), self.subTest(test=envs), self.assertRaises(SystemExit):
                args = [
                    "report",
                    "ocp",
                    "--start-date",
                    str(date.today()),
                    "--minio-upload",
                    "true",
                    "--ocp-cluster-id",
                    "123",
                ]
                options = vars(self.parser.parse_args(args))
                _validate_provider_inputs(self.parser, options)

    def test_ocp_inputs_payload_name_without_minio_upload(self):
        """
        Test where user passes an invalid ocp argument combination.
        """
        with self.assertRaises(SystemExit):
            args = [
                "report",
                "ocp",
                "--start-date",
                str(date.today()),
                "--payload-name",
                "true",
                "--ocp-cluster-id",
                "123",
            ]
            options = vars(self.parser.parse_args(args))
            _validate_provider_inputs(self.parser, options)

    def test_ocp_no_cluster_id(self):
        """
        Test where user passes ocp without cluster id combination.
        """
        with self.assertRaises(SystemExit):
            args = ["report", "ocp", "--start-date", str(date.today())]
            options = vars(self.parser.parse_args(args))
            _validate_provider_inputs(self.parser, options)

    def test_ocp_no_insights_upload(self):
        """
        Test where user passes ocp without insights upload.
        """
        args = ["report", "ocp", "--start-date", str(date.today()), "--ocp-cluster-id", "132"]
        options = vars(self.parser.parse_args(args))
        is_valid, _ = _validate_provider_inputs(self.parser, options)
        self.assertTrue(is_valid)

    def test_ocp_payload_flags(self):
        """Test parsing of OCP packaging flags."""
        args = [
            "report",
            "ocp",
            "--start-date",
            str(date.today()),
            "--ocp-cluster-id",
            "132",
            "--legacy-ocp-payload",
            "--ocp-multi-month-archive",
        ]
        options = vars(self.parser.parse_args(args))
        self.assertTrue(options.get("legacy_ocp_payload"))
        self.assertTrue(options.get("ocp_multi_month_archive"))

    def test_main_no_inputs(self):
        """
        Test execution of main without inputs.
        """
        with self.assertRaises(SystemExit):
            main()

    def test_load_yaml(self):
        """
        Test to load static report yaml file.
        """
        data = load_yaml("tests/aws_static_report.yml")
        self.assertIsNotNone(data)

    def test_load_static_report_data(self):
        """
        Test to load static report data from option.
        """
        options = {"start_date": date.today(), "static_report_file": "tests/aws_static_report.yml"}

        _load_static_report_data(options)
        self.assertIsNotNone(options["static_report_data"])
        self.assertIsNotNone(options["start_date"])
        self.assertIsNotNone(options["end_date"])

        missing_options = {}
        _load_static_report_data(missing_options)
        self.assertIsNone(missing_options.get("static_report_data"))

    def test_load_static_report_data_no_start_date(self):
        """
        Test to load static report data from option with no start date.
        """
        options = {"static_report_file": "tests/aws_static_report.yml"}
        _load_static_report_data(options)
        self.assertIsNotNone(options.get("start_date"))
        self.assertIsNotNone(options.get("end_date"))

    def test_load_static_report_data_azure_dates(self):
        """Test correct dates for Azure.

        Azure is different than AWS/OCP. End date needs to be the next day.
        """
        args = [
            "report",
            "azure",
            "--static-report-file",
            "tests/azure_static_report.yml",
            "--azure-container-name",
            "storage",
            "--azure-report-name",
            "report",
        ]
        options = vars(self.parser.parse_args(args))
        _load_static_report_data(options)
        gen_values = dict(*options.get("static_report_data").get("generators")[0].values())
        self.assertEqual(
            gen_values.get("start_date"),
            str(datetime.now(tz=UTC).replace(microsecond=0, second=0, minute=0, hour=0)),
        )
        self.assertEqual(
            gen_values.get("end_date"),
            str(datetime.now(tz=UTC).replace(microsecond=0, second=0, minute=0) + timedelta(hours=24)),
        )

    def test_invalid_gcp_inputs(self):
        """
        Test where user args from azure, ocp, and aws when creating gcp data.
        """
        with self.assertRaises(SystemExit):
            args = ["report", "gcp", "--start-date", str(date.today()), "--azure-account-name", "account"]
            self.parser.parse_args(args)
        with self.assertRaises(SystemExit):
            args = ["report", "gcp", "--start-date", str(date.today()), "--aws-s3-bucket-name", "mybucket"]
            self.parser.parse_args(args)
        with self.assertRaises(SystemExit):
            args = ["report", "gcp", "--start-date", str(date.today()), "--ocp-cluster-id", "123"]
            self.parser.parse_args(args)

    def test_no_provider_type_fail(self):
        """
        Test that parser fails when no provider type is passed.
        """
        with self.assertRaises(SystemExit):
            options = {}
            _validate_provider_inputs(self.parser, options)

    def test_yml_valid(self):
        """Test the yaml parser."""
        args = ["yaml", "ocp", "-o", "large.yml"]
        self.parser.parse_args(args)

    def test_yml_invalid(self):
        """Test the yaml parser."""
        arg_options = [["ocp"], ["ocp", "-o"]]
        for option in arg_options:
            with self.subTest(additional_options=option), self.assertRaises(SystemExit):
                args = ["yaml"] + option
                self.parser.parse_args(args)

    def test_main_with_yaml_args(self):
        """Test main returns None with valid args."""
        args = ["yaml", "aws", "-o", "large.yml"]
        parsed_args = self.parser.parse_args(args)
        options = vars(parsed_args)
        with patch("nise.yaml_gen.GENERATOR_MAP") as mock_get:
            mock_get.return_value = MockGen()
            with patch.object(builtins, "vars") as mock_options:
                with patch("nise.__main__.argparse.ArgumentParser.parse_args") as mock_args:
                    mock_args.return_value = parsed_args
                    mock_options.return_value = options
                    self.assertIsNone(main())

    def test_run_for_azure_startdates(self):
        """That that fix_dates corrects the azure end_date."""
        start = date.today().replace(day=1)
        args = ["report", "azure", "-s", str(start)]
        parsed_args = self.parser.parse_args(args)
        options = vars(parsed_args)
        _, provider_type = _validate_provider_inputs(self.parser, options)
        self.assertEqual(provider_type, "azure")
        with patch("nise.__main__.azure_create_report"):
            run(provider_type, options)
            self.assertEqual(options.get("end_date").date(), date.today() + timedelta(days=1))

    def test_run_for_azure_enddates(self):
        """That that fix_dates corrects the azure end_date."""
        start = date.today().replace(day=1)
        end = date.today().replace(day=1)
        args = ["report", "azure", "-s", str(start), "-e", str(end)]
        parsed_args = self.parser.parse_args(args)
        options = vars(parsed_args)
        _, provider_type = _validate_provider_inputs(self.parser, options)
        self.assertEqual(provider_type, "azure")
        with patch("nise.__main__.azure_create_report"):
            run(provider_type, options)
            self.assertEqual(options.get("end_date").date(), end + timedelta(days=1))


class MainDateTest(TestCase):
    """Functional data testing class."""

    @patch("nise.__main__.load_yaml")
    def test_aws_dates(self, mock_load):
        """Test that select static-data-file dates return correct dates."""
        aws_gens = [
            {"aws_gen_first": {"start_date": datetime(2020, 6, 1), "end_date": datetime(2020, 6, 1)}},
            {
                "aws_gen_first_second": {
                    "start_date": datetime(2020, 6, 1),
                    "end_date": datetime(2020, 6, 2),
                }
            },
            {"aws_gen_first_start": {"start_date": datetime(2020, 6, 1)}},
            {"aws_gen_last": {"start_date": datetime(2020, 5, 31), "end_date": datetime(2020, 5, 31)}},
            {
                "aws_gen_last_first": {
                    "start_date": datetime(2020, 5, 31),
                    "end_date": datetime(2020, 6, 1),
                }
            },
        ]
        static_report_data = {"generators": aws_gens}
        expected = {
            "aws_gen_first": {
                "start_date": datetime(2020, 6, 1, 0, 0, tzinfo=UTC),
                "end_date": datetime(2020, 6, 1, 0, 0, tzinfo=UTC),
            },
            "aws_gen_first_second": {
                "start_date": datetime(2020, 6, 1, 0, 0, tzinfo=UTC),
                "end_date": datetime(2020, 6, 2, 0, 0, tzinfo=UTC),
            },
            "aws_gen_first_start": {
                "start_date": datetime(2020, 6, 1, 0, 0, tzinfo=UTC),
                "end_date": datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0),
            },
            "aws_gen_last": {
                "start_date": datetime(2020, 5, 31, 0, 0, tzinfo=UTC),
                "end_date": datetime(2020, 5, 31, 0, 0, tzinfo=UTC),
            },
            "aws_gen_last_first": {
                "start_date": datetime(2020, 5, 31, 0, 0, tzinfo=UTC),
                "end_date": datetime(2020, 6, 1, 0, 0, tzinfo=UTC),
            },
        }
        options = {"provider": "aws", "static_report_file": "tests/aws_static_report.yml"}
        mock_load.return_value = static_report_data
        _load_static_report_data(options)
        for generator_dict in options.get("static_report_data").get("generators"):
            for key, attributes in generator_dict.items():
                with self.subTest(key=key):
                    self.assertEqual(attributes.get("start_date"), str(expected.get(key).get("start_date")))
                    self.assertEqual(attributes.get("end_date"), str(expected.get(key).get("end_date")))

    @patch("nise.__main__.load_yaml")
    def test_aws_market_dates(self, mock_load):
        """Test that select static-data-file dates return correct dates."""
        aws_mp_gens = [
            {"aws_mp_gen_first": {"start_date": datetime(2020, 6, 1), "end_date": datetime(2020, 6, 1)}},
            {
                "aws_mp_gen_first_second": {
                    "start_date": datetime(2020, 6, 1),
                    "end_date": datetime(2020, 6, 2),
                }
            },
            {"aws_mp_gen_first_start": {"start_date": datetime(2020, 6, 1)}},
            {
                "aws_mp_gen_last": {
                    "start_date": datetime(2020, 5, 31),
                    "end_date": datetime(2020, 5, 31),
                }
            },
            {
                "aws_mp_gen_last_first": {
                    "start_date": datetime(2020, 5, 31),
                    "end_date": datetime(2020, 6, 1),
                }
            },
        ]
        static_report_data = {"generators": aws_mp_gens}
        expected = {
            "aws_mp_gen_first": {
                "start_date": datetime(2020, 6, 1, 0, 0, tzinfo=UTC),
                "end_date": datetime(2020, 6, 1, 0, 0, tzinfo=UTC),
            },
            "aws_mp_gen_first_second": {
                "start_date": datetime(2020, 6, 1, 0, 0, tzinfo=UTC),
                "end_date": datetime(2020, 6, 2, 0, 0, tzinfo=UTC),
            },
            "aws_mp_gen_first_start": {
                "start_date": datetime(2020, 6, 1, 0, 0, tzinfo=UTC),
                "end_date": datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0),
            },
            "aws_mp_gen_last": {
                "start_date": datetime(2020, 5, 31, 0, 0, tzinfo=UTC),
                "end_date": datetime(2020, 5, 31, 0, 0, tzinfo=UTC),
            },
            "aws_mp_gen_last_first": {
                "start_date": datetime(2020, 5, 31, 0, 0, tzinfo=UTC),
                "end_date": datetime(2020, 6, 1, 0, 0, tzinfo=UTC),
            },
        }
        options = {"provider": "aws-marketplace", "static_report_file": "tests/aws_static_report.yml"}
        mock_load.return_value = static_report_data
        _load_static_report_data(options)
        for generator_dict in options.get("static_report_data").get("generators"):
            for key, attributes in generator_dict.items():
                with self.subTest(key=key):
                    self.assertEqual(attributes.get("start_date"), str(expected.get(key).get("start_date")))
                    self.assertEqual(attributes.get("end_date"), str(expected.get(key).get("end_date")))

    @patch("nise.__main__.load_yaml")
    def test_ocp_dates(self, mock_load):
        """Test that select static-data-file dates return correct dates."""
        ocp_gens = [
            {"ocp_gen_first": {"start_date": "2020-06-01", "end_date": datetime(2020, 6, 1)}},
            {
                "ocp_gen_first_second": {
                    "start_date": datetime(2020, 6, 1),
                    "end_date": datetime(2020, 6, 2),
                }
            },
            {"ocp_gen_first_start": {"start_date": datetime(2020, 6, 1)}},
            {"ocp_gen_last": {"start_date": datetime(2020, 5, 31), "end_date": datetime(2020, 5, 31)}},
            {
                "ocp_gen_last_first": {
                    "start_date": datetime(2020, 5, 31),
                    "end_date": datetime(2020, 6, 1),
                }
            },
            {"ocp_gen_times": {"start_date": "2023-08-01T05", "end_date": "2023-08-02T23:45"}},
        ]
        static_report_data = {"generators": ocp_gens}
        expected = {
            "ocp_gen_first": {
                "start_date": datetime(2020, 6, 1, 0, 0, tzinfo=UTC),
                "end_date": datetime(2020, 6, 1, 0, 0, tzinfo=UTC),
            },
            "ocp_gen_first_second": {
                "start_date": datetime(2020, 6, 1, 0, 0, tzinfo=UTC),
                "end_date": datetime(2020, 6, 2, 0, 0, tzinfo=UTC),
            },
            "ocp_gen_first_start": {
                "start_date": datetime(2020, 6, 1, 0, 0, tzinfo=UTC),
                "end_date": datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0),
            },
            "ocp_gen_last": {
                "start_date": datetime(2020, 5, 31, 0, 0, tzinfo=UTC),
                "end_date": datetime(2020, 5, 31, 0, 0, tzinfo=UTC),
            },
            "ocp_gen_last_first": {
                "start_date": datetime(2020, 5, 31, 0, 0, tzinfo=UTC),
                "end_date": datetime(2020, 6, 1, 0, 0, tzinfo=UTC),
            },
            "ocp_gen_times": {
                "start_date": datetime(2023, 8, 1, 5, 0, tzinfo=UTC),
                "end_date": datetime(2023, 8, 2, 23, 45, tzinfo=UTC),
            },
        }
        options = {"provider": "ocp", "static_report_file": "tests/ocp_static_report.yml"}
        mock_load.return_value = static_report_data
        _load_static_report_data(options)
        for generator_dict in options.get("static_report_data").get("generators"):
            for key, attributes in generator_dict.items():
                with self.subTest(key=key):
                    self.assertEqual(attributes.get("start_date"), str(expected.get(key).get("start_date")))
                    self.assertEqual(attributes.get("end_date"), str(expected.get(key).get("end_date")))

    @patch("nise.__main__.load_yaml")
    def test_month_end_dates_from_yaml(self, mock_load):
        """YAML end times take precedence over missing, default, or explicit CLI dates."""
        start = datetime(2026, 10, 31, 8, tzinfo=UTC)
        end = datetime(2026, 10, 31, 14, tzinfo=UTC)
        cli_end_dates = (
            None,
            datetime(2026, 11, 30, 18, tzinfo=UTC),
            datetime(2026, 10, 31, 7, tzinfo=UTC),
            datetime(2026, 10, 31, 23, tzinfo=UTC),
        )
        for cli_end_date in cli_end_dates:
            with self.subTest(cli_end_date=cli_end_date):
                mock_load.return_value = {
                    "generators": [{"OCPGenerator": {"start_date": start.isoformat(), "end_date": end.isoformat()}}]
                }
                options = {"provider": "ocp", "static_report_file": "tests/ocp_static_report.yml"}
                if cli_end_date is not None:
                    options["end_date"] = cli_end_date

                _load_static_report_data(options)

                self.assertEqual(options["start_date"], start)
                self.assertEqual(options["end_date"], end)

    @patch("nise.__main__.load_yaml")
    def test_month_end_dates_from_cli(self, mock_load):
        """Preserve CLI times for short months, leap years, and year boundaries."""
        for year, month, day in ((2024, 2, 29), (2025, 2, 28), (2026, 4, 30), (2026, 10, 31), (2026, 12, 31)):
            with self.subTest(year=year, month=month):
                mock_load.return_value = {"generators": [{"OCPGenerator": {}}]}
                start = datetime(year, month, day, 8)
                end = datetime(year, month, day, 14, 30)
                options = {
                    "provider": "ocp",
                    "static_report_file": "tests/ocp_static_report.yml",
                    "start_date": start,
                    "end_date": end,
                }

                _load_static_report_data(options)

                self.assertEqual(options["start_date"], start.replace(tzinfo=UTC))
                self.assertEqual(options["end_date"], end.replace(tzinfo=UTC))

    @patch("nise.__main__.load_yaml")
    def test_month_end_uses_latest_generator_date(self, mock_load):
        """The outer boundary includes every generator, regardless of their order."""
        mock_load.return_value = {
            "generators": [
                {"OCPGenerator": {"start_date": "2026-10-31T12:00:00", "end_date": "2026-10-31T14:00:00"}},
                {"OCPGenerator": {"start_date": "2026-10-31T08:00:00", "end_date": "2026-10-31T10:00:00"}},
            ]
        }
        options = {
            "provider": "ocp",
            "static_report_file": "tests/ocp_static_report.yml",
            "end_date": datetime(2026, 10, 31, 9, tzinfo=UTC),
        }

        _load_static_report_data(options)

        self.assertEqual(options["start_date"], datetime(2026, 10, 31, 8, tzinfo=UTC))
        self.assertEqual(options["end_date"], datetime(2026, 10, 31, 14, tzinfo=UTC))

    @patch("nise.__main__.load_yaml")
    def test_non_month_end_dates_keep_month_boundary(self, mock_load):
        """Ranges ending earlier in the month still use the last day's midnight."""
        mock_load.return_value = {
            "generators": [{"OCPGenerator": {"start_date": "2026-10-15T08:00:00", "end_date": "2026-10-16T14:00:00"}}]
        }
        options = {"provider": "ocp", "static_report_file": "tests/ocp_static_report.yml"}

        _load_static_report_data(options)

        self.assertEqual(options["end_date"], datetime(2026, 10, 31, tzinfo=UTC))

    @patch("nise.__main__.load_yaml")
    def test_azure_month_end_dates_use_adjusted_end_date(self, mock_load):
        """Preserve the month-end time after Azure's extra day has been applied."""
        mock_load.return_value = {
            "generators": [{"VMGenerator": {"start_date": "2026-10-30T08:00:00", "end_date": "2026-10-30T14:00:00"}}]
        }
        options = {"provider": "azure", "static_report_file": "tests/azure_static_report.yml"}

        _load_static_report_data(options)

        self.assertEqual(options["end_date"], datetime(2026, 10, 31, 14, tzinfo=UTC))

    @patch("nise.__main__.today", return_value=datetime(2026, 11, 30, 18, tzinfo=UTC))
    @patch("nise.report._write_csv")
    @patch("nise.__main__.load_yaml")
    def test_run_ocp_with_month_end_dates(self, mock_load, mock_write, mock_today):
        """Month-end defaults preserve today's hours and previous-month data."""
        cases = (
            (
                "today",
                (("2026-11-30T08:00:00", None),),
                {"November": (datetime(2026, 11, 30, 8, tzinfo=UTC), 10)},
            ),
            (
                "previous_month_last_day",
                (("2026-10-31T08:00:00", "2026-10-31T14:00:00"),),
                {"October": (datetime(2026, 10, 31, 8, tzinfo=UTC), 6)},
            ),
            (
                "full_previous_month",
                (("2026-10-01T00:00:00", "2026-10-31T23:59:59"),),
                {"October": (datetime(2026, 10, 1, tzinfo=UTC), 31 * 24)},
            ),
            (
                "range_spanning_months",
                (("2026-10-01T00:00:00", None),),
                {
                    "October": (datetime(2026, 10, 1, tzinfo=UTC), 31 * 24),
                    "November": (datetime(2026, 11, 1, tzinfo=UTC), 29 * 24 + 18),
                },
            ),
            (
                "previous_and_current_months",
                (
                    ("2026-10-31T00:00:00", "2026-10-31T23:59:59"),
                    ("2026-11-30T08:00:00", None),
                ),
                {
                    "October": (datetime(2026, 10, 31, tzinfo=UTC), 24),
                    "November": (datetime(2026, 11, 30, 8, tzinfo=UTC), 10),
                },
            ),
        )
        for name, ranges, expected_months in cases:
            with self.subTest(case=name):
                static_data = {"generators": []}
                for start, end in ranges:
                    generator = load_yaml("tests/ocp_static_report.yml")["generators"][0]
                    attributes = generator["OCPGenerator"]
                    attributes["start_date"] = start
                    attributes.pop("end_date")
                    if end is not None:
                        attributes["end_date"] = end
                    static_data["generators"].append(generator)
                mock_load.return_value = static_data
                mock_write.reset_mock()
                options = vars(
                    create_parser().parse_args(
                        [
                            "report",
                            "ocp",
                            "--ocp-cluster-id",
                            "month-end",
                            "--static-report-file",
                            "tests/ocp_static_report.yml",
                            "-w",
                        ]
                    )
                )

                run("ocp", options)

                pod_reports = {
                    os.path.basename(call.args[0]).split("-")[0]: call.args[1]
                    for call in mock_write.call_args_list
                    if call.args[0].endswith("-ocp_pod_usage.csv")
                }
                self.assertEqual(pod_reports.keys(), expected_months.keys())
                for month, (start, hours) in expected_months.items():
                    expected_starts = {
                        (start + timedelta(hours=hour)).strftime("%Y-%m-%d %H:%M:%S %z %Z") for hour in range(hours)
                    }
                    self.assertEqual({row["interval_start"] for row in pod_reports[month]}, expected_starts)

    @patch("nise.__main__.load_yaml")
    def test_azure_dates(self, mock_load):
        """Test that select static-data-file dates return correct dates."""
        azure_gens = [
            {"azure_gen_first": {"start_date": datetime(2020, 6, 1), "end_date": datetime(2020, 6, 1)}},
            {
                "azure_gen_first_second": {
                    "start_date": datetime(2020, 6, 1),
                    "end_date": datetime(2020, 6, 2),
                }
            },
            {"azure_gen_first_start": {"start_date": datetime(2020, 6, 1)}},
            {"azure_gen_last": {"start_date": datetime(2020, 5, 31), "end_date": datetime(2020, 5, 31)}},
            {
                "azure_gen_last_first": {
                    "start_date": datetime(2020, 5, 31),
                    "end_date": datetime(2020, 6, 1),
                }
            },
        ]
        static_report_data = {"generators": azure_gens}
        expected = {
            "azure_gen_first": {
                "start_date": datetime(2020, 6, 1, 0, 0, tzinfo=UTC),
                "end_date": datetime(2020, 6, 2, 0, 0, tzinfo=UTC),
            },
            "azure_gen_first_second": {
                "start_date": datetime(2020, 6, 1, 0, 0, tzinfo=UTC),
                "end_date": datetime(2020, 6, 3, 0, 0, tzinfo=UTC),
            },
            "azure_gen_first_start": {
                "start_date": datetime(2020, 6, 1, 0, 0, tzinfo=UTC),
                "end_date": datetime.now(tz=UTC).replace(microsecond=0, second=0, minute=0) + timedelta(hours=24),
            },
            "azure_gen_last": {
                "start_date": datetime(2020, 5, 31, 0, 0, tzinfo=UTC),
                "end_date": datetime(2020, 6, 1, 0, 0, tzinfo=UTC),
            },
            "azure_gen_last_first": {
                "start_date": datetime(2020, 5, 31, 0, 0, tzinfo=UTC),
                "end_date": datetime(2020, 6, 2, 0, 0, tzinfo=UTC),
            },
        }
        options = {"provider": "azure", "static_report_file": "tests/azure_static_report.yml"}
        mock_load.return_value = static_report_data
        _load_static_report_data(options)
        for generator_dict in options.get("static_report_data").get("generators"):
            for key, attributes in generator_dict.items():
                with self.subTest(key=key):
                    self.assertEqual(attributes.get("start_date"), str(expected.get(key).get("start_date")))
                    self.assertEqual(attributes.get("end_date"), str(expected.get(key).get("end_date")))

    def test_static_report_file_does_not_exist(self):
        """
        Test to load static report data form non existent file.
        """
        options = {"static_report_file": "tests/bogus_file"}

        with self.assertRaises(SystemExit):
            _load_static_report_data(options)
