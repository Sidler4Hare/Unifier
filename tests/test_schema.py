"""Unit tests for the declarative schema helpers and structured UnifierError."""

from dataclasses import dataclass, field
import unittest

from unifier.bridge_protocol import BridgeError
from unifier.errors import ERR_INVALID_RECORD, MultilinuxError, UnifierError
from unifier.file_access import AccessError
from unifier import schema


class SchemaTests(unittest.TestCase):
    def test_unifier_error_preserves_str_and_exposes_code_and_hint(self):
        plain = UnifierError("plain error")
        self.assertEqual(str(plain), "plain error")
        self.assertIsNone(plain.code)
        self.assertIsNone(plain.hint)
        self.assertIs(MultilinuxError, UnifierError)

        coded = UnifierError("bad field", code=ERR_INVALID_RECORD, hint="fix field")
        self.assertEqual(str(coded), "bad field")
        self.assertEqual(coded.code, ERR_INVALID_RECORD)
        self.assertEqual(coded.hint, "fix field")

    def test_bool_is_rejected_by_int_and_schema_version_helpers(self):
        for bad in (True, False, "1", None, 1.5):
            with self.subTest(bad=bad):
                with self.assertRaises(UnifierError) as ctx:
                    schema.require_int({"n": bad}, "n")
                self.assertEqual(ctx.exception.code, ERR_INVALID_RECORD)
                with self.assertRaises(UnifierError):
                    schema.check_schema_version(bad, max_version=2)

        self.assertEqual(schema.require_int({"n": 0}, "n", minimum=0), 0)
        self.assertIsNone(schema.opt_int({}, "n"))
        self.assertIsNone(schema.opt_int({"n": None}, "n"))
        with self.assertRaises(UnifierError):
            schema.opt_int({"n": False}, "n")
        with self.assertRaises(UnifierError):
            schema.require_int({"n": 0}, "n", minimum=1)

    def test_strings_choices_paths_sha256_and_lists(self):
        self.assertEqual(schema.require_str({"s": "ok"}, "s"), "ok")
        with self.assertRaises(UnifierError):
            schema.require_str({"s": ""}, "s")
        self.assertEqual(schema.require_str({"s": ""}, "s", allow_empty=True), "")

        self.assertEqual(schema.require_choice({"m": "a"}, "m", {"a", "b"}), "a")
        with self.assertRaisesRegex(UnifierError, "unknown m"):
            schema.require_choice({"m": "c"}, "m", {"a", "b"})
        self.assertIsNone(schema.opt_choice({}, "m", {"a", "b"}))

        self.assertEqual(schema.require_abs_path("/tmp/ok", "bad path", normalized=True), "/tmp/ok")
        for bad in ("rel/path", "/tmp/\x00bad", "/tmp/\nbad", 123):
            with self.assertRaises(UnifierError):
                schema.require_abs_path(bad, "bad path")
        with self.assertRaisesRegex(UnifierError, "not normalized"):
            schema.require_abs_path("/tmp/../etc", "bad path", normalized=True, norm_message="not normalized")

        digest = "a" * 64
        self.assertEqual(schema.require_sha256(f"sha256:{digest}", "bad", prefix="sha256:"), f"sha256:{digest}")
        for bad in ("A" * 64, "a" * 63, "g" * 64, 123):
            with self.assertRaises(UnifierError):
                schema.require_sha256(bad, "bad")

        self.assertEqual(schema.require_str_list({"x": ["a"]}, "x", "bad"), ["a"])
        with self.assertRaises(UnifierError):
            schema.require_str_list({"x": ["a", ""]}, "x", "bad", allow_empty_item=False)

    def test_custom_error_class(self):
        class CustomError(ValueError):
            pass

        with self.assertRaises(CustomError):
            schema.require_dict([], "must be object", error_cls=CustomError)

    def test_unifier_error_subclasses_preserve_code(self):
        self.assertEqual(AccessError("ACCESS_URI_INVALID", "bad").code, "ACCESS_URI_INVALID")
        self.assertEqual(AccessError("msg").code, "ACCESS_DELIVERY_FAILED")
        self.assertEqual(BridgeError("bad-json", "x").code, "bad-json")

        class PreSetCodeError(UnifierError):
            def __init__(self, msg):
                self.code = "CUSTOM"
                super().__init__(msg)

        self.assertEqual(PreSetCodeError("msg").code, "CUSTOM")

    def test_uuid_bool_number_and_relative_parts_helpers(self):
        uid = "12345678-1234-5678-abcd-567812345678"
        self.assertEqual(schema.require_uuid({"u": uid}, "u"), uid)
        self.assertIsNone(schema.opt_uuid({}, "u"))
        self.assertIsNone(schema.opt_uuid({"u": None}, "u"))
        for bad in (123, "not-a-uuid", uid.upper()):
            with self.assertRaises(UnifierError):
                schema.check_uuid(bad, "item")

        self.assertIs(schema.require_bool({"b": True}, "b"), True)
        for bad in (1, "true", None):
            with self.assertRaises(UnifierError):
                schema.require_bool({"b": bad}, "b")

        self.assertEqual(schema.require_number({"x": 1.5}, "x"), 1.5)
        self.assertIsNone(schema.opt_number({"x": None}, "x"))
        for bad in (True, False, "1", float("nan"), float("inf")):
            with self.assertRaises(UnifierError):
                schema.require_number({"x": bad}, "x")

        self.assertEqual(schema.require_relative_parts("a/b/c", "rel"), ["a", "b", "c"])
        for bad in ("", "/abs", "a/../b", "a/./b", "a//b", "a/\x00b", "a/\nb"):
            with self.assertRaises(UnifierError):
                schema.require_relative_parts(bad, "rel")

    def test_bind_options_validates_unknown_missing_and_override_kwargs(self):
        @dataclass(frozen=True)
        class SampleOptions:
            required_timeout: int | None
            flag: bool = False
            items: tuple[str, ...] = field(default_factory=tuple)

        opts = schema.bind_options(SampleOptions, "fn", None, {"required_timeout": 5})
        self.assertEqual((opts.required_timeout, opts.flag, opts.items), (5, False, ()))
        updated = schema.bind_options(SampleOptions, "fn", opts, {"flag": True})
        self.assertEqual((updated.required_timeout, updated.flag), (5, True))
        with self.assertRaisesRegex(TypeError, r"unexpected keyword argument 'bogus'"):
            schema.bind_options(SampleOptions, "fn", None, {"required_timeout": 1, "bogus": 2})
        with self.assertRaisesRegex(TypeError, r"missing required keyword-only argument: 'required_timeout'"):
            schema.bind_options(SampleOptions, "fn", None, {"flag": True})
        with self.assertRaisesRegex(TypeError, r"options must be SampleOptions"):
            schema.bind_options(SampleOptions, "fn", object(), {})


if __name__ == "__main__":
    unittest.main()
