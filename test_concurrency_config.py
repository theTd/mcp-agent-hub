"""Concurrency config: tolerant parsing, strict API validation, raw-file updates, capacity error."""
import unittest
from dataclasses import FrozenInstanceError

from concurrency_policy import (
    DEFAULT_MAX_QUEUE,
    DEFAULT_QUEUE_TIMEOUT_SEC,
    MAX_CONCURRENCY_VALUE,
    MAX_QUEUE_LIMIT,
    MAX_QUEUE_TIMEOUT_SEC,
    CapacityError,
    ConcurrencyConfig,
    ConcurrencyLimit,
    ConcurrencyValidationError,
    apply_engine_concurrency_to_raw,
    concurrency_limit,
    normalize_concurrency_config,
    validate_engine_concurrency_update,
)


class ListLogger:
    """Collects warnings so a test can assert what was skipped and why."""

    def __init__(self):
        self.messages = []

    def warning(self, message, *args, **kwargs):
        self.messages.append(message if not args else message % args)

    def texts(self):
        return "\n".join(str(message) for message in self.messages)


class DefaultConfigTests(unittest.TestCase):
    def test_defaults_are_unlimited(self):
        cfg = normalize_concurrency_config(None)
        self.assertEqual(cfg.default, None)
        self.assertEqual(cfg.engines, {})
        self.assertEqual(cfg.model_groups, {})
        self.assertEqual(cfg.max_queue, DEFAULT_MAX_QUEUE)
        self.assertEqual(cfg.queue_timeout_sec, DEFAULT_QUEUE_TIMEOUT_SEC)
        self.assertEqual(DEFAULT_MAX_QUEUE, 200)
        self.assertEqual(DEFAULT_QUEUE_TIMEOUT_SEC, 0)
        self.assertEqual(MAX_QUEUE_LIMIT, 1000)
        self.assertEqual(MAX_QUEUE_TIMEOUT_SEC, 86400)
        self.assertEqual(MAX_CONCURRENCY_VALUE, 64)

    def test_empty_section_is_also_default(self):
        self.assertEqual(normalize_concurrency_config({}).to_dict(), ConcurrencyConfig().to_dict())

    def test_non_dict_top_level_is_tolerated(self):
        for raw in ("concurrency", 7, [("claude", 4)], 4.5, True):
            with self.subTest(raw=raw):
                logger = ListLogger()
                cfg = normalize_concurrency_config(raw, logger=logger)
                self.assertEqual(cfg, ConcurrencyConfig())
                self.assertIn("must be an object", logger.texts())

    def test_to_dict_round_trips_and_is_deep_copied(self):
        cfg = ConcurrencyConfig(
            default=6,
            engines={"claude": 4},
            model_groups={"claude": {"zenmux": 2}},
            max_queue=50,
            queue_timeout_sec=30,
        )
        payload = cfg.to_dict()
        self.assertEqual(
            set(payload),
            {"default", "engines", "model_groups", "max_queue", "queue_timeout_sec"},
        )
        self.assertEqual(payload["model_groups"], {"claude": {"zenmux": 2}})
        payload["engines"]["claude"] = 99
        payload["model_groups"]["claude"]["zenmux"] = 99
        self.assertEqual(cfg.engines, {"claude": 4})
        self.assertEqual(cfg.model_groups, {"claude": {"zenmux": 2}})
        self.assertEqual(cfg.to_dict()["engines"], {"claude": 4})

    def test_config_and_limit_are_frozen(self):
        cfg = ConcurrencyConfig()
        with self.assertRaises(FrozenInstanceError):
            cfg.default = 3
        limit = ConcurrencyLimit(engine=4, group=None)
        with self.assertRaises(FrozenInstanceError):
            limit.engine = 8
        self.assertTrue(limit.has_limit)
        self.assertFalse(ConcurrencyLimit(engine=None, group=None).has_limit)
        self.assertTrue(ConcurrencyLimit(engine=None, group=2).has_limit)


class ParsingTests(unittest.TestCase):
    def test_full_section_is_read(self):
        raw = {
            "default": 6,
            "engines": {"claude": 4, "codex": 2},
            "model_groups": {"claude": {"zenmux": 2}, "codex": {"google": 1}},
            "max_queue": 50,
            "queue_timeout_sec": 30,
        }
        cfg = normalize_concurrency_config(raw)
        self.assertEqual(cfg.default, 6)
        self.assertEqual(cfg.engines, {"claude": 4, "codex": 2})
        self.assertEqual(cfg.model_groups, {"claude": {"zenmux": 2}, "codex": {"google": 1}})
        self.assertEqual(cfg.max_queue, 50)
        self.assertEqual(cfg.queue_timeout_sec, 30)

    def test_zero_and_none_mean_unlimited_and_are_not_stored(self):
        cfg = normalize_concurrency_config(
            {
                "default": 0,
                "engines": {"claude": None, "codex": 0},
                "model_groups": {"claude": {"zenmux": 0, "google": None}},
            }
        )
        self.assertIsNone(cfg.default)
        self.assertEqual(cfg.engines, {})
        self.assertEqual(cfg.model_groups, {})

    def test_non_int_values_are_rejected_not_coerced(self):
        for bad in (True, False, 4.0, 4.5, "4", "four", [], {}, -1, -64):
            with self.subTest(bad=bad):
                logger = ListLogger()
                cfg = normalize_concurrency_config(
                    {"default": bad, "engines": {"claude": bad}},
                    logger=logger,
                )
                self.assertIsNone(cfg.default)
                self.assertEqual(cfg.engines, {})
                self.assertTrue(logger.messages)

    def test_oversized_values_are_truncated_with_a_warning(self):
        logger = ListLogger()
        cfg = normalize_concurrency_config(
            {"default": 500, "engines": {"claude": 65}, "model_groups": {"claude": {"zenmux": 9999}}},
            logger=logger,
        )
        self.assertEqual(cfg.default, MAX_CONCURRENCY_VALUE)
        self.assertEqual(cfg.engines, {"claude": MAX_CONCURRENCY_VALUE})
        self.assertEqual(cfg.model_groups, {"claude": {"zenmux": MAX_CONCURRENCY_VALUE}})
        self.assertIn("truncating to 64", logger.texts())

    def test_exactly_max_is_kept(self):
        cfg = normalize_concurrency_config({"engines": {"claude": MAX_CONCURRENCY_VALUE}})
        self.assertEqual(cfg.engines, {"claude": MAX_CONCURRENCY_VALUE})

    def test_max_queue_is_clamped(self):
        cases = {
            -5: 0,
            0: 0,
            7: 7,
            MAX_QUEUE_LIMIT: MAX_QUEUE_LIMIT,
            5000: MAX_QUEUE_LIMIT,
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_concurrency_config({"max_queue": raw}).max_queue, expected)
        for bad in (True, 1.5, "200", None, []):
            with self.subTest(bad=bad):
                cfg = normalize_concurrency_config({"max_queue": bad})
                self.assertEqual(cfg.max_queue, DEFAULT_MAX_QUEUE)

    def test_queue_timeout_is_clamped(self):
        cases = {
            -1: 0,
            0: 0,
            60: 60,
            MAX_QUEUE_TIMEOUT_SEC: MAX_QUEUE_TIMEOUT_SEC,
            10**7: MAX_QUEUE_TIMEOUT_SEC,
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                cfg = normalize_concurrency_config({"queue_timeout_sec": raw})
                self.assertEqual(cfg.queue_timeout_sec, expected)
        for bad in (False, 2.5, "30", None):
            with self.subTest(bad=bad):
                self.assertEqual(
                    normalize_concurrency_config({"queue_timeout_sec": bad}).queue_timeout_sec,
                    DEFAULT_QUEUE_TIMEOUT_SEC,
                )

    def test_unknown_engines_are_skipped_when_a_catalog_is_given(self):
        logger = ListLogger()
        cfg = normalize_concurrency_config(
            {
                "engines": {"claude": 4, "mystery": 8},
                "model_groups": {"claude": {"zenmux": 2}, "mystery": {"zenmux": 2}},
            },
            known_engines=(name for name in ("claude", "codex")),
            logger=logger,
        )
        self.assertEqual(cfg.engines, {"claude": 4})
        self.assertEqual(cfg.model_groups, {"claude": {"zenmux": 2}})
        self.assertIn("unknown engine 'mystery'", logger.texts())

    def test_without_a_catalog_any_engine_name_is_kept(self):
        cfg = normalize_concurrency_config({"engines": {"whatever": 3}})
        self.assertEqual(cfg.engines, {"whatever": 3})

    def test_engine_names_are_stripped_and_blank_ones_skipped(self):
        logger = ListLogger()
        cfg = normalize_concurrency_config(
            {"engines": {" claude ": 4, "": 2, "   ": 2, 5: 3}}, logger=logger
        )
        self.assertEqual(cfg.engines, {"claude": 4})
        self.assertIn("blank or non-string engine name", logger.texts())

    def test_group_names_are_stripped_and_illegal_ones_skipped(self):
        logger = ListLogger()
        cfg = normalize_concurrency_config(
            {
                "model_groups": {
                    "claude": {
                        " zenmux ": 3,
                        "google": 2,
                        "a/b": 1,
                        "two words": 1,
                        "": 1,
                        "../../../": 1,
                    }
                }
            },
            logger=logger,
        )
        self.assertEqual(cfg.model_groups, {"claude": {"zenmux": 3, "google": 2}})
        self.assertIn("unusable group name", logger.texts())

    def test_empty_group_dicts_are_trimmed(self):
        cfg = normalize_concurrency_config(
            {"model_groups": {"claude": {}, "codex": {"zenmux": 0}, "gemini": {"google": None}}}
        )
        self.assertEqual(cfg.model_groups, {})

    def test_malformed_sub_sections_are_ignored(self):
        logger = ListLogger()
        cfg = normalize_concurrency_config(
            {"engines": ["claude"], "model_groups": {"claude": 4, "codex": {"zenmux": 2}}},
            logger=logger,
        )
        self.assertEqual(cfg.engines, {})
        self.assertEqual(cfg.model_groups, {"codex": {"zenmux": 2}})
        self.assertIn("concurrency.engines must be an object", logger.texts())
        self.assertIn("concurrency.model_groups.claude must be an object", logger.texts())

    def test_section_is_parsed_without_a_logger(self):
        cfg = normalize_concurrency_config({"engines": {"claude": "nope"}})
        self.assertEqual(cfg.engines, {})


class LimitResolutionTests(unittest.TestCase):
    cfg = ConcurrencyConfig(
        default=6,
        engines={"claude": 4},
        model_groups={"claude": {"zenmux": 2}},
    )

    def test_engine_override_beats_default(self):
        self.assertEqual(concurrency_limit(self.cfg, "claude").engine, 4)
        self.assertEqual(concurrency_limit(self.cfg, "codex").engine, 6)

    def test_group_limit_applies_on_top_of_the_engine(self):
        limit = concurrency_limit(self.cfg, "claude", "zenmux")
        self.assertEqual((limit.engine, limit.group), (4, 2))
        self.assertTrue(limit.has_limit)

    def test_other_group_and_no_group_have_no_group_limit(self):
        self.assertIsNone(concurrency_limit(self.cfg, "claude", "google").group)
        self.assertIsNone(concurrency_limit(self.cfg, "claude").group)
        self.assertIsNone(concurrency_limit(self.cfg, "codex", "zenmux").group)

    def test_group_alone_still_limits(self):
        cfg = ConcurrencyConfig(model_groups={"claude": {"zenmux": 2}})
        limit = concurrency_limit(cfg, "claude", "zenmux")
        self.assertEqual((limit.engine, limit.group), (None, 2))
        self.assertTrue(limit.has_limit)

    def test_unlimited_everything(self):
        limit = concurrency_limit(ConcurrencyConfig(), "claude", "zenmux")
        self.assertEqual((limit.engine, limit.group), (None, None))
        self.assertFalse(limit.has_limit)


class ValidationTests(unittest.TestCase):
    engines = ("claude", "codex")

    def test_engine_and_groups_accept_limits(self):
        engine_limit, groups = validate_engine_concurrency_update(
            "claude", 8, {"zenmux": 2}, valid_engines=self.engines
        )
        self.assertEqual(engine_limit, 8)
        self.assertEqual(groups, {"zenmux": 2})

    def test_max_value_is_accepted(self):
        self.assertEqual(
            validate_engine_concurrency_update(
                "claude", MAX_CONCURRENCY_VALUE, {"zenmux": MAX_CONCURRENCY_VALUE},
                valid_engines=self.engines,
            )[0],
            MAX_CONCURRENCY_VALUE,
        )

    def test_none_and_zero_clear_the_engine_limit(self):
        for value in (None, 0):
            with self.subTest(value=value):
                engine_limit, groups = validate_engine_concurrency_update(
                    "claude", value, None, valid_engines=self.engines
                )
                self.assertIsNone(engine_limit)
                self.assertEqual(groups, {})

    def test_empty_group_mapping_is_legal(self):
        self.assertEqual(
            validate_engine_concurrency_update("claude", 4, {}, valid_engines=self.engines),
            (4, {}),
        )

    def test_group_entries_with_none_or_zero_are_cleared(self):
        engine_limit, groups = validate_engine_concurrency_update(
            "claude", 4, {"zenmux": None, "google": 0, "kimi": 3}, valid_engines=self.engines
        )
        self.assertEqual(engine_limit, 4)
        self.assertEqual(groups, {"kimi": 3})

    def test_group_names_are_stripped(self):
        self.assertEqual(
            validate_engine_concurrency_update(
                "claude", None, {" zenmux ": 2}, valid_engines=self.engines
            )[1],
            {"zenmux": 2},
        )

    def test_unknown_engine_is_rejected(self):
        with self.assertRaises(ConcurrencyValidationError) as caught:
            validate_engine_concurrency_update("mystery", 4, None, valid_engines=self.engines)
        self.assertIn("mystery", str(caught.exception))
        self.assertIn("claude", str(caught.exception))

    def test_bad_engine_limits_are_rejected(self):
        for bad in (True, False, 1.5, 4.0, "4", -1, -64, 65, 1000, [], {}, "  "):
            with self.subTest(bad=bad):
                with self.assertRaises(ConcurrencyValidationError):
                    validate_engine_concurrency_update(
                        "claude", bad, None, valid_engines=self.engines
                    )

    def test_bad_group_containers_are_rejected(self):
        for bad in ("zenmux", 4, ["zenmux"], True):
            with self.subTest(bad=bad):
                with self.assertRaises(ConcurrencyValidationError):
                    validate_engine_concurrency_update(
                        "claude", 4, bad, valid_engines=self.engines
                    )

    def test_bad_group_keys_are_rejected(self):
        for bad in ("", "   ", 5, None, True):
            with self.subTest(bad=bad):
                with self.assertRaises(ConcurrencyValidationError):
                    validate_engine_concurrency_update(
                        "claude", 4, {bad: 2}, valid_engines=self.engines
                    )

    def test_bad_group_values_are_rejected(self):
        for bad in (True, 1.5, "2", -1, 65, [], {}):
            with self.subTest(bad=bad):
                with self.assertRaises(ConcurrencyValidationError):
                    validate_engine_concurrency_update(
                        "claude", 4, {"zenmux": bad}, valid_engines=self.engines
                    )

    def test_group_must_be_available_and_the_error_lists_the_choices(self):
        engine_limit, groups = validate_engine_concurrency_update(
            "claude", 4, {"zenmux": 2}, valid_engines=self.engines,
            available_groups=("zenmux", "google"),
        )
        self.assertEqual((engine_limit, groups), (4, {"zenmux": 2}))
        with self.assertRaises(ConcurrencyValidationError) as caught:
            validate_engine_concurrency_update(
                "claude", 4, {"nope": 2}, valid_engines=self.engines,
                available_groups=("zenmux", "google"),
            )
        message = str(caught.exception)
        self.assertIn("nope", message)
        self.assertIn("zenmux", message)
        self.assertIn("google", message)

    def test_available_groups_is_optional(self):
        self.assertEqual(
            validate_engine_concurrency_update(
                "claude", 4, {"anything": 2}, valid_engines=self.engines
            )[1],
            {"anything": 2},
        )

    def test_generator_of_valid_engines_works(self):
        self.assertEqual(
            validate_engine_concurrency_update(
                "codex", 2, None, valid_engines=(name for name in self.engines)
            ),
            (2, {}),
        )


class ApplyToRawTests(unittest.TestCase):
    def raw(self):
        return {
            "default_engine": "claude",
            "concurrency": {
                "default": 6,
                "max_queue": 40,
                "queue_timeout_sec": 15,
                "engines": {"codex": 2},
                "model_groups": {"codex": {"google": 1}},
            },
        }

    def test_sets_engine_and_group_and_keeps_everything_else(self):
        raw = self.raw()
        section = apply_engine_concurrency_to_raw(raw, "claude", 4, {"zenmux": 2})
        self.assertEqual(
            section,
            {
                "default": 6,
                "max_queue": 40,
                "queue_timeout_sec": 15,
                "engines": {"codex": 2, "claude": 4},
                "model_groups": {"codex": {"google": 1}, "claude": {"zenmux": 2}},
            },
        )
        self.assertIs(raw["concurrency"], section)
        self.assertEqual(raw["default_engine"], "claude")

    def test_clearing_the_engine_limit_keeps_other_engines(self):
        raw = self.raw()
        raw["concurrency"]["model_groups"]["claude"] = {"zenmux": 2}
        apply_engine_concurrency_to_raw(raw, "codex", None, {})
        self.assertNotIn("engines", raw["concurrency"])
        # An empty group map clears codex's own section; another engine's caps stay.
        self.assertEqual(raw["concurrency"]["model_groups"], {"claude": {"zenmux": 2}})
        self.assertEqual(raw["concurrency"]["default"], 6)

    def test_group_caps_are_replaced_as_a_whole_set(self):
        raw = self.raw()
        raw["concurrency"]["model_groups"]["claude"] = {"zenmux": 2, "google": 3}
        # The caller hands the complete validated map: what it does not name is cleared, so a cap
        # really can be removed (the validator drops None/0 before this call ever runs).
        section = apply_engine_concurrency_to_raw(raw, "claude", 4, {"google": 3})
        self.assertEqual(section["model_groups"]["claude"], {"google": 3})

    def test_removing_the_last_group_drops_the_empty_dict(self):
        raw = self.raw()
        apply_engine_concurrency_to_raw(raw, "codex", 2, {"google": None})
        self.assertNotIn("model_groups", raw["concurrency"])

    def test_clearing_both_leaves_the_other_fields_alone(self):
        raw = self.raw()
        section = apply_engine_concurrency_to_raw(raw, "codex", None, {"google": None})
        self.assertEqual(section, {"default": 6, "max_queue": 40, "queue_timeout_sec": 15})
        self.assertEqual(raw["concurrency"], section)

    def test_missing_or_broken_section_is_replaced_safely(self):
        raw = {"agents": ["claude"], "concurrency": "bad"}
        section = apply_engine_concurrency_to_raw(raw, "claude", 3, {"zenmux": 1})
        self.assertEqual(section, {"engines": {"claude": 3}, "model_groups": {"claude": {"zenmux": 1}}})
        self.assertEqual(raw["agents"], ["claude"])

        raw = {"concurrency": {"engines": "nope", "model_groups": ["nope"], "default": 5}}
        section = apply_engine_concurrency_to_raw(raw, "claude", 3, {"zenmux": 1})
        self.assertEqual(
            section,
            {"default": 5, "engines": {"claude": 3}, "model_groups": {"claude": {"zenmux": 1}}},
        )

    def test_input_is_not_shared_with_the_result(self):
        raw = self.raw()
        groups = {"zenmux": 2}
        section = apply_engine_concurrency_to_raw(raw, "claude", 4, groups)
        groups["zenmux"] = 99
        self.assertEqual(section["model_groups"]["claude"], {"zenmux": 2})

    def test_result_round_trips_through_the_parser(self):
        raw = self.raw()
        apply_engine_concurrency_to_raw(raw, "claude", 4, {"zenmux": 2})
        cfg = normalize_concurrency_config(raw["concurrency"])
        self.assertEqual(cfg.default, 6)
        self.assertEqual(cfg.engines, {"codex": 2, "claude": 4})
        self.assertEqual(cfg.model_groups, {"codex": {"google": 1}, "claude": {"zenmux": 2}})


class ClearGroupThroughValidationTests(unittest.TestCase):
    """The API path: validate one engine's new limits, then write that whole set into the file.

    A saved group cap must be clearable, so the update replaces the engine's whole group section
    with the validated result instead of merging into what is already there.
    """

    engines = ("google", "claude", "codex")

    def save(self, raw, engine, max_concurrency, model_group_limits):
        engine_limit, groups = validate_engine_concurrency_update(
            engine, max_concurrency, model_group_limits, valid_engines=self.engines
        )
        return apply_engine_concurrency_to_raw(raw, engine, engine_limit, groups)

    def test_a_cleared_group_is_removed_and_its_neighbour_kept(self):
        raw = {"concurrency": {"model_groups": {"google": {"google": 2, "clay": 3}, "codex": {"zen": 1}}}}
        section = self.save(raw, "google", 4, {"google": None, "clay": 3})
        self.assertEqual(section["model_groups"]["google"], {"clay": 3})
        # Another engine's caps are never touched by this engine's update.
        self.assertEqual(section["model_groups"]["codex"], {"zen": 1})

    def test_clearing_every_group_removes_the_engines_group_section(self):
        raw = {"concurrency": {"model_groups": {"google": {"google": 2, "clay": 3}, "codex": {"zen": 1}}}}
        section = self.save(raw, "google", 4, {"google": None, "clay": None})
        self.assertNotIn("google", section["model_groups"])
        self.assertIn("codex", section["model_groups"])

    def test_zero_clears_like_none(self):
        raw = {"concurrency": {"model_groups": {"google": {"google": 2}}}}
        section = self.save(raw, "google", 2, {"google": 0})
        self.assertNotIn("model_groups", section)
        self.assertEqual(section["engines"], {"google": 2})

    def test_an_empty_or_null_group_map_removes_the_whole_section(self):
        for empty in ({}, None):
            with self.subTest(empty=empty):
                raw = {"concurrency": {"model_groups": {"google": {"google": 2, "clay": 3},
                                                        "codex": {"zen": 1}}}}
                section = self.save(raw, "google", 4, empty)
                self.assertNotIn("google", section["model_groups"])
                self.assertEqual(section["model_groups"]["codex"], {"zen": 1})

    def test_a_set_group_survives_the_round_trip_through_the_parser(self):
        raw = {}
        section = self.save(raw, "google", 3, {"clay": 3})
        cfg = normalize_concurrency_config(section)
        self.assertEqual(cfg.engines, {"google": 3})
        self.assertEqual(cfg.model_groups, {"google": {"clay": 3}})
        section = self.save(raw, "google", None, {})
        cfg = normalize_concurrency_config(section)
        self.assertEqual(cfg.engines, {})
        self.assertEqual(cfg.model_groups, {})


class CapacityErrorTests(unittest.TestCase):
    def test_error_payload_carries_the_capacity_snapshot(self):
        capacity = {"reason": "engine_full", "engine": "claude", "active": 4, "limit": 4}
        error = CapacityError("claude 已达并发上限 4", capacity=capacity)
        payload = error.to_dict()
        self.assertEqual(payload["error"], "engine_full")
        self.assertEqual(payload["message"], "claude 已达并发上限 4")
        self.assertEqual(payload["capacity"], capacity)
        self.assertEqual(str(error), "claude 已达并发上限 4")
        self.assertIsInstance(error, RuntimeError)

    def test_missing_reason_falls_back_to_capacity_full(self):
        for capacity in ({}, {"reason": None}, {"reason": ""}):
            with self.subTest(capacity=capacity):
                error = CapacityError("full", capacity=capacity)
                self.assertEqual(error.to_dict()["error"], "capacity_full")
                self.assertEqual(error.to_dict()["capacity"], capacity)

    def test_capacity_is_copied_not_shared(self):
        capacity = {"reason": "queue_full", "queue_depth": 200}
        error = CapacityError("queue full", capacity=capacity)
        capacity["queue_depth"] = 999
        self.assertEqual(error.capacity["queue_depth"], 200)
        payload = error.to_dict()
        payload["capacity"]["queue_depth"] = 1
        self.assertEqual(error.capacity["queue_depth"], 200)

    def test_payload_is_json_serialisable(self):
        import json

        error = CapacityError("full", capacity={"reason": "group_full", "group": "zenmux", "limit": 2})
        self.assertEqual(json.loads(json.dumps(error.to_dict()))["error"], "group_full")

    def test_kwarg_is_required(self):
        with self.assertRaises(TypeError):
            CapacityError("full")


if __name__ == "__main__":
    unittest.main()
