# SPDX-License-Identifier: Apache-2.0
"""Tests for where a new instance runs: the --type rules and the options text."""
import pytest

from kirak.cli.deploy import placement

OPTIONS = {
    "targets": [
        {"target": "edge", "available": True, "cost": "free", "price": None, "reason": None, "name": "Edge"},
        {"target": "essential", "available": True, "cost": "extra", "price": "7.00", "reason": None,
         "name": "Essential", "past_allowance": "pause"},
    ],
    "dedicated": {"target": "dedicated", "location": "nbg1", "sizes": [
        {"size": "cx23", "name": "Small", "cores": 2, "memory_gb": 4, "disk_gb": 40, "price": "4.50"},
        {"size": "cx33", "name": "Medium", "cores": 4, "memory_gb": "8.0", "disk_gb": 80, "price": "9.00"},
    ]},
}
BYOC = {
    "target": "byoc", "available": True, "reason": None,
    "clouds": [
        {"cloud": "aws", "name": "AWS EC2", "default_region": "us-east-1", "default_size": "t3.medium",
         "credentials": ["KIRAK_HOSTING_AWS_ACCESS_KEY", "KIRAK_HOSTING_AWS_SECRET_KEY"],
         "regions": [{"region": "eu-west-1", "name": "Ireland"}, {"region": "us-east-1", "name": "N. Virginia"}],
         "sizes": [{"size": "t3.small", "name": "2 vCPU / 2 GB"}, {"size": "t3.medium", "name": "2 vCPU / 4 GB"}]},
    ],
}
WITH_BYOC = {**OPTIONS, "byoc": BYOC}
WITH_TYPES = {"targets": [
    OPTIONS["targets"][0],
    {"target": "essential", "available": True, "cost": "included", "price": None, "reason": None, "name": "Essential",
     "past_allowance": "pause"},
    {"target": "elastic", "available": True, "cost": "extra", "price": "15.00", "reason": None, "name": "Elastic",
     "past_allowance": "bill"},
], "dedicated": None}
class TestCheck:
    @pytest.mark.parametrize("instance_type, size", [(None, None), ("edge", None), ("essential", None),
                                                     ("elastic", None), ("dedicated", "cx23")])
    def test_each_type_is_accepted(self, instance_type, size):
        assert placement.check(instance_type, size) is None

    def test_edge_is_reachable_by_a_flag(self):
        """On a plan with Edge and a Cloud Run type, no flag reached Edge."""
        assert placement.check("edge", None) is None

    @pytest.mark.parametrize("size, cloud, region", [
        (None, "aws", None), ("t3.small", "aws", "eu-west-1"), (None, "digitalocean", None)])
    def test_an_instance_in_your_own_cloud_needs_a_cloud(self, size, cloud, region):
        """Which clouds there are is Studio's to say, not a list in the CLI."""
        assert placement.check("own-cloud", size, cloud, region) is None

    @pytest.mark.parametrize("instance_type, size, cloud, region, message", [
        ("own-cloud", None, None, None, "--type own-cloud needs --cloud NAME. `kirak deploy --options` lists the clouds"),
        ("own-cloud", None, "", None, "--type own-cloud needs --cloud"),
        ("dedicated", "cx23", "aws", None, "--cloud and --region are only for --type own-cloud"),
        ("edge", None, None, "eu-west-1", "--cloud and --region are only for --type own-cloud"),
        (None, None, "aws", None, "--size, --cloud and --region go with --type"),
        (None, "cx23", None, None, "--size, --cloud and --region go with --type"),
        ("dedicated", None, None, None, "--type dedicated needs --size"),
        ("dedicated", "", None, None, "--type dedicated needs --size"),
        ("elastic", "cx23", None, None, "--size is only for --type dedicated"),
        ("kirak-cloud", None, None, None, "--type must be one of edge, essential, elastic, dedicated, own-cloud"),
        ("vps", "cx23", None, None, "--type must be one of"),
        ("byoc", None, "aws", None, "--type must be one of"),
    ])
    def test_anything_else_says_why(self, instance_type, size, cloud, region, message):
        problem = placement.check(instance_type, size, cloud, region)

        assert problem.code == placement.BAD_HOST and message in problem.message


@pytest.mark.parametrize("instance_type, target", [("edge", "edge"), ("essential", "essential"), ("elastic", "elastic"),
                                                   ("dedicated", "dedicated"), ("own-cloud", "byoc")])
def test_each_type_is_studios_target_one_to_one(instance_type, target):
    assert placement.studio_target(instance_type) == target
    assert placement.type_of(target) == instance_type


def test_the_options_shown_give_each_place_its_type():
    shown = placement.shown(WITH_BYOC)

    assert [(row["target"], row["type"]) for row in shown["targets"]] == [("edge", "edge"), ("essential", "essential")]
    assert shown["dedicated"]["type"] == "dedicated" and shown["byoc"]["type"] == "own-cloud"
    assert placement.render_options(shown) == placement.render_options(WITH_BYOC)


class TestRenderOptions:
    def test_each_place_is_a_row_of_the_menu_with_its_flags(self):
        """The rows of the terminal's menu, in its order, as a table."""
        assert placement.render_options(OPTIONS).splitlines() == [
            "Where a new instance can run:",
            "",
            "  Type                     Flags                           Cost",
            "  Edge                     --type edge                     Available",
            "  Essential                --type essential                $7.00/month, bought in Kirak Studio, paused "
            "at its monthly allowance",
            "  Dedicated server Small   --type dedicated --size small   $4.50/month, bought in Kirak Studio: 2 vCPU, "
            "4 GB RAM, 40 GB disk",
            "  Dedicated server Medium  --type dedicated --size medium  $9.00/month, bought in Kirak Studio: 4 vCPU, "
            "8 GB RAM, 80 GB disk",
        ]

    def test_the_plan_and_its_free_included_instances_head_it(self):
        options = {**OPTIONS, "plan": {"name": "agency", "display_name": "Agency"},
                   "instances": {"included": 8, "used": 2}}

        assert placement.render_options(options).splitlines()[0] == (
            "Where a new instance can run (Agency plan: 6 included instances free):")

    def test_a_dedicated_server_is_named_by_kirak_s_size_never_the_provider_s(self):
        """Studio's options still carry the provider's code (cx23) and location (nbg1)."""
        text = placement.render_options(OPTIONS)

        assert "cx23" not in text and "cx33" not in text and "nbg1" not in text

    def test_a_type_that_is_not_available_says_why_after_the_rest(self):
        options = {"targets": [{"target": "essential", "available": False, "cost": "included", "price": None,
                                "reason": "Your plan includes 1 instance(s) and they are all in use.",
                                "name": "Essential"}, OPTIONS["targets"][0]],
                   "dedicated": None, "byoc": None}

        lines = placement.render_options(options).splitlines()
        assert lines[3:5] == ["  Edge       --type edge  Available",
                              "  Essential  -            not available. Your plan includes 1 instance(s) and they are "
                              "all in use."]
        assert lines[-1] == "More instances: upgrade your plan or buy one in Kirak Studio, https://studio.kirak.io"

    def test_with_no_size_for_sale_there_is_no_dedicated_line(self):
        options = {"targets": OPTIONS["targets"], "dedicated": {"target": "dedicated", "location": "nbg1", "sizes": []}}

        assert "dedicated" not in placement.render_options(options)

    def test_essential_and_elastic_each_have_their_cost_and_rule(self):
        lines = placement.render_options(WITH_TYPES).splitlines()

        assert "  Essential  --type essential  Available, paused at its monthly allowance" in lines
        assert ("  Elastic    --type elastic    $15.00/month, bought in Kirak Studio, usage past the allowance billed, "
                "never paused") in lines

    def test_no_provider_is_named(self):
        text = placement.render_options(OPTIONS)
        assert all(name not in text for name in ("workers", "cloud_run", "Cloud Run", "kirak-cloud", "vps"))


class TestYourOwnCloudInTheOptions:
    def test_each_cloud_is_a_row_and_its_details_are_one_command_away(self):
        lines = placement.render_options(WITH_BYOC).splitlines()

        assert "  Own cloud: AWS EC2       --type own-cloud --cloud aws    Billed by your cloud account" in lines
        assert "KIRAK_HOSTING_AWS_ACCESS_KEY" not in "\n".join(lines)
        assert lines[-1] == "A cloud's regions and sizes: kirak deploy --options --cloud NAME [--region REGION]"

    def test_the_cloud_asked_about_is_listed_with_its_regions_and_sizes(self):
        lines = placement.render_options(WITH_BYOC, "aws").splitlines()

        details = lines.index("Own cloud: AWS EC2 (--type own-cloud --cloud aws). Your cloud account bills it, not Kirak.")
        assert lines[details + 1:] == [
            "  Credentials  added in Kirak Studio",
            "  Regions      eu-west-1 (Ireland), us-east-1 (N. Virginia, default)",
            "  Usual sizes  t3.small (2 vCPU / 2 GB), t3.medium (2 vCPU / 4 GB, default)"]

    def test_an_account_without_it_is_told_why(self):
        options = {**OPTIONS, "byoc": {"target": "byoc", "available": False, "clouds": [],
                                       "reason": "Bring Your Own Cloud is available on the Agency plan."}}

        assert ("  Own cloud                -                               not available. Bring Your Own Cloud is "
                "available on the Agency plan.") in placement.render_options(options).splitlines()

    def test_an_older_studio_that_says_nothing_about_it_lists_nothing(self):
        assert "own-cloud" not in placement.render_options(OPTIONS)
