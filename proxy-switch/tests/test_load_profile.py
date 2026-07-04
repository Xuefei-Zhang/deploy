"""Seam 4: profiles/loader — load_profile, list_available_profiles, print_profile_summary."""
import sys
import os
import json

import pytest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from profiles.loader import load_profile, list_available_profiles, print_profile_summary


class TestLoadProfile:
    """load_profile loads a profile JSON and adds metadata."""

    def test_load_existing_profile(self):
        profile = load_profile("vllm-prod")
        assert isinstance(profile, dict)
        assert profile["_profile_name"] == "vllm-prod"
        assert profile["_profile_path"].endswith("vllm-prod.json")
        # Should have the engine field from the JSON
        assert "engine" in profile

    def test_load_nonexistent_profile_raises(self):
        with pytest.raises(SystemExit):
            load_profile("this-does-not-exist")

    def test_load_profile_adds_path(self):
        profile = load_profile("qwopus-prod")
        assert "qwopus-prod.json" in profile["_profile_path"]

    def test_load_profile_preserves_fields(self):
        profile = load_profile("vllm-prod")
        assert profile.get("name")
        assert profile.get("engine")
        assert profile.get("port")

    def test_all_profiles_loadable(self):
        """Every .json file in profiles/ can be loaded."""
        profiles = list_available_profiles()
        for name in profiles:
            p = load_profile(name)
            assert p["_profile_name"] == name


class TestListAvailableProfiles:
    """list_available_profiles returns sorted list of profile names."""

    def test_returns_list_of_strings(self):
        names = list_available_profiles()
        assert isinstance(names, list)
        assert all(isinstance(n, str) for n in names)

    def test_returns_sorted(self):
        names = list_available_profiles()
        assert names == sorted(names)

    def test_strips_json_extension(self):
        names = list_available_profiles()
        for name in names:
            assert not name.endswith(".json")

    def test_includes_known_profiles(self):
        names = list_available_profiles()
        assert "vllm-prod" in names
        assert "qwopus-prod" in names
        assert "qwen35b-prod" in names

    def test_no_hidden_files(self):
        """Files starting with . should not be included."""
        names = list_available_profiles()
        for name in names:
            assert not name.startswith(".")


class TestPrintProfileSummary:
    """print_profile_summary prints human-readable profile info."""

    def test_print_output(self, capsys):
        print_profile_summary("vllm-prod")
        captured = capsys.readouterr()
        assert "vllm-prod" in captured.out
        assert "Profile:" in captured.out

    def test_print_shows_engine(self, capsys):
        print_profile_summary("vllm-prod")
        captured = capsys.readouterr()
        assert "Engine:" in captured.out

    def test_print_shows_port(self, capsys):
        print_profile_summary("vllm-prod")
        captured = capsys.readouterr()
        assert "Port:" in captured.out
