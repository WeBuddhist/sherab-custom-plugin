"""Tests for the course-override ZIP trigger."""
from unittest.mock import patch

from django.test import TestCase
from edx_toggles.toggles.testutils import override_waffle_flag
from opaque_keys.edx.keys import CourseKey

from openedx.core.djangoapps.waffle_utils.models import WaffleFlagCourseOverrideModel
from openedx.features.offline_mode.toggles import ENABLE_OFFLINE_MODE

COURSE_ID = CourseKey.from_string("course-v1:test+OFFT3+2026")


class BuildZipsWhenOverrideSavedTest(TestCase):
    def _save(self, flag, choice, enabled):
        with self.captureOnCommitCallbacks(execute=True):
            WaffleFlagCourseOverrideModel.objects.create(
                waffle_flag=flag,
                course_id=COURSE_ID,
                override_choice=choice,
                enabled=enabled,
            )

    @patch("offline_content.signals.generate_offline_content_for_course.apply_async")
    def test_force_on_queues_the_build(self, apply_async):
        self._save("offline_mode.enable_offline_mode", "on", True)
        apply_async.assert_called_once_with([str(COURSE_ID)])

    @patch("offline_content.signals.generate_offline_content_for_course.apply_async")
    def test_other_flag_does_nothing(self, apply_async):
        self._save("some_other.flag", "on", True)
        apply_async.assert_not_called()

    @patch("offline_content.signals.generate_offline_content_for_course.apply_async")
    def test_force_off_does_nothing(self, apply_async):
        self._save("offline_mode.enable_offline_mode", "off", True)
        apply_async.assert_not_called()

    @override_waffle_flag(ENABLE_OFFLINE_MODE, active=True)
    @patch("offline_content.signals.generate_offline_content_for_course.apply_async")
    def test_disabled_row_does_nothing_even_when_global_flag_is_on(self, apply_async):
        self._save("offline_mode.enable_offline_mode", "on", False)
        apply_async.assert_not_called()