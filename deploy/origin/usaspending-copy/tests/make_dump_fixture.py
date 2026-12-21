#!/usr/bin/env python3
"""Make the tiny synthetic USAspending database download the dump tests read (tests/fixtures/usaspending-db_20261206.zip).

    python3 tests/make_dump_fixture.py PG_BIN_DIR [OUT.zip]

PG_BIN_DIR holds initdb, pg_ctl, psql and pg_dump (PostgreSQL 16; any 14-17 works). The script makes a throwaway
cluster in a temporary folder, creates the tables the copy takes from the dump (the columns USAspending's models
name, plus a few others), fills them with a handful of rows chosen to exercise every query path and the COPY escapes
(tabs, newlines, backslashes, quotes, non-ASCII text, NULLs, arrays), adds a table the copy does not take, dumps it
with pg_dump --format=directory and zips the folder the way the real download is laid out (one top folder holding
toc.dat and the data files). The zip is committed, so the tests need no Postgres; tests/test_dump.py remakes it when
USASPENDING_TEST_PG_BIN is set and checks the result reads the same.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT = os.path.join(HERE, "fixtures", "usaspending-db_20261206.zip")


def H(prefix_value: str) -> str:
    """SQL for USAspending's recipient hash of a literal 'uei-...' / 'duns-...' / 'name-...' text."""
    return f"md5(upper('{prefix_value}'))::uuid"


SQL = f"""
CREATE SCHEMA rpt; CREATE SCHEMA raw; CREATE SCHEMA int;

CREATE TABLE rpt.recipient_lookup (
    id bigserial PRIMARY KEY, recipient_hash uuid UNIQUE, legal_business_name text, duns text, uei text,
    parent_uei text, parent_duns text, parent_legal_business_name text, address_line_1 text, address_line_2 text,
    city text, state text, zip5 text, zip4 text, country_code text, congressional_district text,
    business_types_codes text[], update_date timestamp with time zone NOT NULL, source text NOT NULL,
    alternate_names text[]);
INSERT INTO rpt.recipient_lookup (recipient_hash, legal_business_name, duns, uei, parent_uei, address_line_1, city,
    state, zip5, zip4, country_code, congressional_district, business_types_codes, update_date, source, alternate_names)
VALUES
 ({H('uei-AAA111111111')}, 'ACME WIDGETS LLC', '111111111', 'AAA111111111', 'PPP111111111', '1 MAIN ST', 'RESTON',
  'VA', '20190', '1234', 'USA', '11.0', '{{2X,A2}}', '2026-11-01 10:00:00+00', 'sam',
  '{{"ACME WIDGETS, L.L.C.","ACME	TAB"}}'),
 ({H('uei-PPP111111111')}, 'ACME HOLDINGS INC', '999999999', 'PPP111111111', NULL, '9 PARK AVE', 'NEW YORK', 'NY',
  '10001', NULL, 'UNITED STATES', 'NY12', '{{}}', '2026-11-02 10:00:00+00', 'sam', '{{}}'),
 ({H('uei-CCC333333333')}, 'ACME SERVICES', '333333333', 'CCC333333333', 'PPP111111111', NULL, 'AUSTIN', 'TX',
  '78701', NULL, 'USA', '25', NULL, '2026-11-03 10:00:00+00', 'sam', '{{}}'),
 ({H('uei-BBB222222222')}, 'BETA TECH, INC.', '222222222', 'BBB222222222', NULL, E'2 SIDE\\\\RD', 'DENVER', 'CO',
  '80202', NULL, 'USA', '01', NULL, '2026-11-04 10:00:00+00', 'sam', '{{"BETA \\"TECH\\""}}'),
 ({H('uei-DDD444444444')}, 'MÜLLER ENGINEERING', NULL, 'DDD444444444', NULL, NULL, 'BERLIN', NULL, NULL, NULL,
  'DEU', NULL, NULL, '2026-11-05 10:00:00+00', 'fabs', NULL),
 ({H('name-MULTIPLE RECIPIENTS')}, 'MULTIPLE RECIPIENTS', NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL,
  NULL, NULL, '2026-11-06 10:00:00+00', 'fabs', NULL);

CREATE TABLE rpt.recipient_profile (
    id bigserial PRIMARY KEY, recipient_level character varying(1) NOT NULL, recipient_hash uuid,
    recipient_unique_id text, uei text, parent_uei text, recipient_name text, recipient_affiliations text[] NOT NULL,
    award_types text[] NOT NULL, last_12_months numeric(23,2) NOT NULL, last_12_contracts numeric(23,2) NOT NULL,
    last_12_grants numeric(23,2) NOT NULL, last_12_direct_payments numeric(23,2) NOT NULL,
    last_12_loans numeric(23,2) NOT NULL, last_12_other numeric(23,2) NOT NULL, last_12_months_count integer NOT NULL);
INSERT INTO rpt.recipient_profile (recipient_level, recipient_hash, recipient_unique_id, uei, parent_uei,
    recipient_name, recipient_affiliations, award_types, last_12_months, last_12_contracts, last_12_grants,
    last_12_direct_payments, last_12_loans, last_12_other, last_12_months_count)
VALUES
 ('C', {H('uei-AAA111111111')}, '111111111', 'AAA111111111', 'PPP111111111', 'ACME WIDGETS LLC', '{{PPP111111111}}',
  '{{contract}}', 1, 1, 0, 0, 0, 0, 1),
 ('P', {H('uei-PPP111111111')}, '999999999', 'PPP111111111', NULL, 'ACME HOLDINGS INC',
  '{{AAA111111111,CCC333333333,EEE555555555}}', '{{contract}}', 1, 1, 0, 0, 0, 0, 1),
 ('R', {H('uei-PPP111111111')}, '999999999', 'PPP111111111', NULL, 'ACME HOLDINGS INC', '{{}}', '{{}}', 0, 0, 0,
  0, 0, 0, 0),
 ('C', {H('uei-CCC333333333')}, '333333333', 'CCC333333333', 'PPP111111111', 'ACME SERVICES', '{{PPP111111111}}',
  '{{contract}}', 1, 1, 0, 0, 0, 0, 1),
 ('R', {H('uei-BBB222222222')}, '222222222', 'BBB222222222', NULL, 'BETA TECH, INC.', '{{}}',
  '{{grant,loans,"direct payment"}}', 1, 0, 1, 0, 0, 0, 1),
 ('R', {H('uei-DDD444444444')}, NULL, 'DDD444444444', NULL, 'MÜLLER ENGINEERING', '{{}}', '{{}}', 0, 0, 0, 0, 0,
  0, 0),
 ('R', {H('name-MULTIPLE RECIPIENTS')}, NULL, NULL, NULL, 'MULTIPLE RECIPIENTS', '{{}}', '{{grant}}', 5, 0, 5, 0, 0,
  0, 1);

CREATE TABLE int.duns (
    broker_duns_id text PRIMARY KEY, awardee_or_recipient_uniqu text, legal_business_name text, dba_name text,
    ultimate_parent_unique_ide text, ultimate_parent_legal_enti text, address_line_1 text, city text, state text,
    zip text, country_code text, business_types_codes text[], entity_structure text, update_date date NOT NULL,
    uei text, ultimate_parent_uei text);
INSERT INTO int.duns (broker_duns_id, legal_business_name, business_types_codes, entity_structure, update_date, uei)
VALUES ('d1', 'ACME WIDGETS LLC', '{{2X,A2,QF}}', '2L', '2026-10-01', 'AAA111111111'),
       ('d0', 'ACME WIDGETS LLC', '{{A8}}', NULL, '2025-10-01', 'AAA111111111'),
       ('d2', 'SOMEONE ELSE', '{{A8}}', NULL, '2026-10-01', 'ZZZ999999999');

CREATE TABLE rpt.transaction_search (
    transaction_id bigint NOT NULL PRIMARY KEY, award_id bigint, transaction_unique_id text NOT NULL,
    usaspending_unique_transaction_id text, modification_number text, generated_unique_award_id text,
    action_date date, fiscal_action_date date, last_modified_date timestamp without time zone, fiscal_year integer,
    award_certified_date date, award_fiscal_year integer, create_date timestamp with time zone,
    update_date timestamp with time zone, award_update_date timestamp with time zone, award_date_signed date,
    etl_update_date timestamp with time zone, is_fpds boolean NOT NULL, type text, type_description text,
    action_type text, award_category text, transaction_description text, award_amount numeric(23,2),
    generated_pragmatic_obligation numeric(23,2), federal_action_obligation numeric(23,2),
    original_loan_subsidy_cost numeric(23,2), face_value_loan_guarantee numeric(23,2), recipient_hash uuid,
    recipient_levels text[], recipient_uei text, recipient_name_raw text, recipient_name text,
    recipient_unique_id text, parent_recipient_hash uuid, parent_uei text, parent_recipient_name_raw text,
    parent_recipient_name text, parent_recipient_unique_id text, business_categories text[],
    federal_accounts jsonb, officer_1_name text);
INSERT INTO rpt.transaction_search (transaction_id, award_id, transaction_unique_id, generated_unique_award_id,
    action_date, last_modified_date, fiscal_year, is_fpds, type, award_category, transaction_description,
    generated_pragmatic_obligation, federal_action_obligation, original_loan_subsidy_cost, face_value_loan_guarantee,
    recipient_hash, recipient_levels, recipient_uei, recipient_name_raw, recipient_name, recipient_unique_id,
    parent_recipient_hash, parent_uei, parent_recipient_name_raw, parent_recipient_unique_id, business_categories,
    federal_accounts)
VALUES
 (1, 1001, 'T1', 'CONT_AWD_A1_9700_-NONE-_-NONE-', '2026-03-01', '2026-03-02 01:00:00', 2026, true, 'C',
  'contract', E'line1\\nline2\\ttab', 100.00, 100.00, NULL, NULL, {H('uei-AAA111111111')}, '{{C}}', 'AAA111111111',
  'Acme Widgets LLC', 'ACME WIDGETS LLC', '111111111', {H('uei-PPP111111111')}, 'PPP111111111', 'ACME HOLDINGS',
  '999999999', '{{category_business,small_business}}', '[{{"a": 1}}]'),
 (2, 1001, 'T2', 'CONT_AWD_A1_9700_-NONE-_-NONE-', '2026-11-20', '2026-12-01 02:00:00', 2027, true, 'C',
  'contract', 'mod 1', 50.50, 50.50, NULL, NULL, {H('uei-AAA111111111')}, '{{C}}', 'AAA111111111',
  'Acme Widgets LLC', 'ACME WIDGETS LLC', '111111111', {H('uei-PPP111111111')}, 'PPP111111111', 'ACME HOLDINGS',
  '999999999', '{{category_business,woman_owned_business}}', NULL),
 (3, 1002, 'T3', 'CONT_AWD_A2_9700_-NONE-_-NONE-', '2025-06-01', '2025-06-02 00:00:00', 2025, true, 'D',
  'contract', NULL, 1000.00, 1000.00, NULL, NULL, {H('uei-CCC333333333')}, '{{C}}', 'CCC333333333',
  'ACME SERVICES', 'ACME SERVICES', '333333333', {H('uei-PPP111111111')}, 'PPP111111111', 'ACME HOLDINGS',
  '999999999', '{{}}', NULL),
 (4, 1003, 'T4', 'ASST_NON_G1_7530', '2026-02-01', '2026-02-02 00:00:00', 2026, false, '04', 'grant', 'grant',
  2000.00, 2000.00, NULL, NULL, {H('uei-BBB222222222')}, '{{R}}', 'BBB222222222', 'BETA TECH INC',
  'BETA TECH, INC.', '222222222', NULL, NULL, NULL, NULL, '{{nonprofit}}', NULL),
 (5, 1004, 'T5', 'ASST_NON_L1_1200', '2026-04-01', '2026-04-02 00:00:00', 2026, false, '07', 'loans', 'loan',
  30.00, 0.00, 30.00, 5000.00, {H('uei-BBB222222222')}, '{{R}}', 'BBB222222222', 'BETA TECH INC',
  'BETA TECH, INC.', '222222222', NULL, NULL, NULL, NULL, '{{nonprofit}}', NULL),
 (6, 1001, 'T6', 'CONT_AWD_A1_9700_-NONE-_-NONE-', '2005-01-01', '2005-01-02 00:00:00', 2005, true, 'C',
  'contract', 'before the index', 7.00, 7.00, NULL, NULL, {H('uei-AAA111111111')}, '{{C}}', 'AAA111111111',
  'Acme Widgets LLC', 'ACME WIDGETS LLC', '111111111', {H('uei-PPP111111111')}, 'PPP111111111', 'ACME HOLDINGS',
  '999999999', '{{}}', NULL);

CREATE TABLE rpt.award_search (
    award_id bigint NOT NULL PRIMARY KEY, category text, type text, type_description text,
    generated_unique_award_id text, display_award_id text, update_date timestamp with time zone, piid text,
    fain text, uri text, total_obligation numeric(23,2), description text, total_subsidy_cost numeric(23,2),
    total_loan_value numeric(23,2), recipient_hash uuid, recipient_name text, recipient_unique_id text,
    recipient_uei text, parent_uei text, action_date date, date_signed date, last_modified_date timestamp,
    period_of_performance_start_date date, period_of_performance_current_end_date date,
    awarding_agency_id integer, funding_agency_id integer, awarding_toptier_agency_name text,
    funding_toptier_agency_name text, awarding_toptier_agency_code text, funding_toptier_agency_code text,
    awarding_subtier_agency_code text, funding_subtier_agency_code text, parent_award_piid text,
    base_exercised_options_val numeric(23,2), base_and_all_options_value numeric(23,2), subaward_count integer,
    total_subaward_amount numeric(23,2), latest_transaction_id bigint, earliest_transaction_id bigint);
INSERT INTO rpt.award_search (award_id, category, type, generated_unique_award_id, display_award_id, piid, fain,
    total_obligation, awarding_agency_id, funding_agency_id, parent_award_piid, subaward_count, total_subaward_amount)
VALUES (1001, 'contract', 'C', 'CONT_AWD_A1_9700_-NONE-_-NONE-', 'A1', 'A1', NULL, 157.50, 10, 10, NULL, 3, 450.25),
       (1002, 'contract', 'D', 'CONT_AWD_A2_9700_-NONE-_-NONE-', 'A2', 'A2', NULL, 1000.00, 10, 11, NULL, 0, NULL),
       (1003, 'grant', '04', 'ASST_NON_G1_7530', 'G1', NULL, 'G1', 2000.00, 11, 11, NULL, 0, NULL);

CREATE TABLE rpt.subaward_search (
    broker_subaward_id bigint NOT NULL PRIMARY KEY, unique_award_key text, award_id bigint, subaward_number text,
    subaward_description text, sub_action_date date, subaward_amount numeric(23,2),
    sub_awardee_or_recipient_legal text, prime_award_group text, action_date date,
    broker_updated_at timestamp with time zone);
INSERT INTO rpt.subaward_search VALUES
 (5, 'CONT_AWD_A1_9700_-NONE-_-NONE-', 1001, 'S-2', E'second\\\\part', '2026-05-01', 200.25, 'SUB TWO', 'procurement',
  '2026-03-01', '2026-12-01 00:00:00+00'),
 (6, 'CONT_AWD_A1_9700_-NONE-_-NONE-', 1001, 'S-1', E'first\\tline\\nnext', '2026-04-01', 150.00, 'SUB ONE',
  'procurement', '2026-03-01', '2026-12-01 00:00:00+00'),
 (7, 'CONT_AWD_A1_9700_-NONE-_-NONE-', 1001, 'S-3', 'third', NULL, 100.00, 'SUB «THREE»', 'procurement',
  '2026-03-01', '2026-12-01 00:00:00+00'),
 (8, 'ASST_NON_G1_7530', 1003, 'G-1', 'grant sub', '2026-03-01', 10.00, 'GRANT SUB', 'grant', '2026-02-01', NULL);

CREATE TABLE public.dabs_submission_window_schedule (id integer PRIMARY KEY, period_start_date timestamp,
    period_end_date timestamp, submission_start_date timestamp, submission_due_date timestamp,
    certification_due_date timestamp, submission_reveal_date timestamp, submission_fiscal_year integer,
    submission_fiscal_quarter integer, submission_fiscal_month integer, is_quarter boolean);
INSERT INTO public.dabs_submission_window_schedule
SELECT 100 + fy - 2017, NULL, NULL, NULL, make_timestamp(fy, 11, 14, 0, 0, 0), NULL, make_timestamp(fy, 11, 15, 0, 0, 0),
       fy, 4, 12, false FROM generate_series(2017, 2026) fy;
INSERT INTO public.dabs_submission_window_schedule VALUES
 (200, NULL, NULL, NULL, '2026-12-01', NULL, '2026-12-02', 2027, 1, 1, false),
 (201, NULL, NULL, NULL, '2027-02-01', NULL, '2027-02-02', 2027, 1, 2, false);

CREATE TABLE public.submission_attributes (submission_id integer PRIMARY KEY, submission_window_id integer,
    published_date timestamp with time zone, certified_date timestamp with time zone, toptier_code text,
    reporting_agency_name text, reporting_period_start date, reporting_period_end date, reporting_fiscal_year integer,
    reporting_fiscal_quarter integer, reporting_fiscal_period integer, quarter_format_flag boolean,
    is_final_balances_for_fy boolean, create_date timestamp with time zone, update_date timestamp with time zone,
    history jsonb);
INSERT INTO public.submission_attributes (submission_id, submission_window_id, published_date, toptier_code,
    reporting_agency_name, reporting_fiscal_year, reporting_fiscal_quarter, reporting_fiscal_period,
    quarter_format_flag, is_final_balances_for_fy)
SELECT fy, 100 + fy - 2017, make_timestamptz(fy, 11, 10, 12, 0, 0, 'UTC'), '097', 'Department of Defense', fy, 4, 12,
       false, true FROM generate_series(2017, 2026) fy;
INSERT INTO public.submission_attributes (submission_id, submission_window_id, published_date, toptier_code,
    reporting_agency_name, reporting_fiscal_year, reporting_fiscal_quarter, reporting_fiscal_period,
    quarter_format_flag, is_final_balances_for_fy)
VALUES (3001, 200, '2026-11-25 12:00:00+00', '097', 'Department of Defense', 2027, 1, 1, false, false),
       (3002, 201, '2027-01-25 12:00:00+00', '097', 'Department of Defense', 2027, 1, 2, false, false);

CREATE TABLE public.federal_account (id integer PRIMARY KEY, agency_identifier text, main_account_code text,
    account_title text, federal_account_code text, parent_toptier_agency_id integer);
INSERT INTO public.federal_account VALUES (1, '097', '0100', 'Operation and Maintenance, Defense-Wide', '097-0100', 20),
                                          (2, '097', '0400', 'Research, Development', '097-0400', 20);
CREATE TABLE public.treasury_appropriation_account (treasury_account_identifier integer PRIMARY KEY,
    federal_account_id integer, tas_rendering_label text, account_title text, agency_id text);
INSERT INTO public.treasury_appropriation_account VALUES (51, 1, '097-X-0100-000', 'O&M', '097'),
                                                         (52, 2, '097-2026-0400-000', 'RDT&E', '097');
CREATE TABLE public.object_class (id integer PRIMARY KEY, major_object_class text, major_object_class_name text,
    object_class text, object_class_name text, direct_reimbursable text, direct_reimbursable_name text,
    create_date timestamp with time zone, update_date timestamp with time zone);
INSERT INTO public.object_class (id, object_class, object_class_name) VALUES (61, '25.2', 'Other services'),
                                                                             (62, '41.0', 'Grants');
CREATE TABLE public.ref_program_activity (id integer PRIMARY KEY, program_activity_code text,
    program_activity_name text, budget_year text);
INSERT INTO public.ref_program_activity VALUES (71, '0001', 'OPERATIONS', '2026'), (72, '0002', 'RESEARCH', '2026');
CREATE TABLE public.disaster_emergency_fund_code (code text PRIMARY KEY, public_law text, title text,
    group_name text, urls text, earliest_public_law_enactment_date date);
INSERT INTO public.disaster_emergency_fund_code (code, title, group_name) VALUES ('L', 'COVID', 'covid_19'),
                                                                                ('Q', 'Not designated', NULL);
CREATE TABLE public.toptier_agency (toptier_agency_id integer PRIMARY KEY, toptier_code text, abbreviation text,
    name text, mission text, website text);
INSERT INTO public.toptier_agency VALUES (20, '097', 'DOD', 'Department of Defense', NULL, NULL),
                                         (21, '075', 'HHS', 'Department of Health and Human Services', NULL, NULL);
CREATE TABLE public.subtier_agency (subtier_agency_id integer PRIMARY KEY, subtier_code text, abbreviation text,
    name text);
INSERT INTO public.subtier_agency VALUES (30, '9700', 'DOD', 'Department of Defense'), (31, '7530', 'CDC', 'CDC');
CREATE TABLE public.agency (id integer PRIMARY KEY, create_date timestamp with time zone,
    update_date timestamp with time zone, toptier_agency_id integer, subtier_agency_id integer, toptier_flag boolean,
    user_selectable boolean);
INSERT INTO public.agency VALUES (10, NULL, NULL, 20, 30, true, true), (11, NULL, NULL, 21, 31, true, true);
CREATE TABLE public.ref_country_code (country_code text PRIMARY KEY, country_name text, latest_population integer);
INSERT INTO public.ref_country_code VALUES ('USA', 'UNITED STATES', NULL), ('DEU', 'GERMANY', NULL);
CREATE TABLE public.external_data_type (external_data_type_id integer PRIMARY KEY, name text, description text);
INSERT INTO public.external_data_type VALUES (1, 'fpds', NULL);
CREATE TABLE public.external_data_load_date (external_data_load_date_id integer PRIMARY KEY,
    last_load_date timestamp with time zone, external_data_type_id integer);
INSERT INTO public.external_data_load_date VALUES (1, '2026-12-06 04:00:00+00', 1);

CREATE TABLE public.financial_accounts_by_awards (financial_accounts_by_awards_id integer PRIMARY KEY,
    distinct_award_key text, treasury_account_id integer, submission_id integer, award_id bigint,
    program_activity_id integer, object_class_id integer, piid text, parent_award_id text, fain text, uri text,
    disaster_emergency_fund_code text, transaction_obligated_amount numeric(23,2),
    gross_outlay_amount_by_award_cpe numeric(23,2),
    ussgl487200_down_adj_pri_ppaid_undel_orders_oblig_refund_cpe numeric(23,2),
    ussgl497200_down_adj_pri_paid_deliv_orders_oblig_refund_cpe numeric(23,2), last_modified_date date);
INSERT INTO public.financial_accounts_by_awards VALUES
 (801, 'A1|||', 51, 2026, 1001, 71, 61, 'A1', NULL, NULL, NULL, 'L', 120.00, 80.00, -5.00, NULL, '2026-11-10'),
 (802, 'A1|||', 52, 2025, 1001, 72, 61, 'A1', NULL, NULL, NULL, 'Q', 30.00, 10.00, NULL, 1.00, '2025-11-10'),
 (803, 'A1|||', 51, 3001, 1001, 71, 61, 'A1', NULL, NULL, NULL, 'Q', 0.00, 0.00, NULL, NULL, '2026-11-25'),
 (804, 'A1|||', 52, 3002, 1001, 72, 62, 'A1', NULL, NULL, NULL, 'L', 99.00, NULL, NULL, NULL, '2027-01-25'),
 (805, 'A2|||', 51, 2026, NULL, 71, 61, 'A2', NULL, NULL, NULL, 'Q', 5.00, NULL, NULL, NULL, '2026-11-10'),
 (806, 'A2|||', 51, 2026, 1002, 71, 61, 'A2', NULL, NULL, NULL, 'Q', 7.00, NULL, NULL, NULL, '2026-11-10');

-- A table the copy does not take, with data.
CREATE TABLE raw.source_procurement_transaction (detached_award_procurement_id bigint, piid text);
INSERT INTO raw.source_procurement_transaction VALUES (1, 'A1'), (2, 'A2');
"""


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if r.returncode:
        sys.exit(f"{os.path.basename(cmd[0])} failed: {r.stderr.strip()[-2000:]}")
    return r


def make(pg_bin: str, out: str) -> str:
    tmp = tempfile.mkdtemp(prefix="dumpfix-")
    data, sock = os.path.join(tmp, "data"), os.path.join(tmp, "s")
    os.makedirs(sock)
    port = "55433"
    b = lambda n: os.path.join(pg_bin, n)  # noqa: E731
    try:
        run([b("initdb"), "-D", data, "-U", "postgres", "-A", "trust", "-E", "UTF8", "--locale=C"])
        run([b("pg_ctl"), "-D", data, "-o", f"-p {port} -k {sock} -c listen_addresses='' -c TimeZone=UTC",
             "-l", os.path.join(tmp, "log"), "start", "-w"])
        conn = ["-h", sock, "-p", port, "-U", "postgres"]
        run([b("psql"), *conn, "-q", "-v", "ON_ERROR_STOP=1", "-d", "postgres", "-c", SQL])
        dump_dir = os.path.join(tmp, "usaspending-db-dump-dir")
        run([b("pg_dump"), *conn, "-Fd", "-Z", "6", "-f", dump_dir, "postgres"])
        os.makedirs(os.path.dirname(out), exist_ok=True)
        if os.path.exists(out):
            os.unlink(out)
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as zf:
            for name in sorted(os.listdir(dump_dir)):
                info = zipfile.ZipInfo(f"usaspending-db-dump-dir/{name}", date_time=(2026, 12, 6, 0, 0, 0))
                with open(os.path.join(dump_dir, name), "rb") as f:
                    zf.writestr(info, f.read())
        return out
    finally:
        subprocess.run([b("pg_ctl"), "-D", data, "stop", "-m", "fast"], capture_output=True)
        time.sleep(0.2)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    print(make(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else DEFAULT_OUT))
