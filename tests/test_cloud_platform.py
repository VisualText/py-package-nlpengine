"""cloud_platform_key() picks a runner whose library loads on this host.

Every Linux host builds on linux-22.04 (glibc 2.35), whatever its distro:
a library linked against an older glibc loads on any newer one, while the
linux-latest runner links against a glibc newer than Debian's or Ubuntu
24.04's (issue #52). An argument or NLPPLUS_CLOUD_PLATFORM overrides it.
"""

import os
import unittest
from unittest import mock

from NLPPlus import cloud


class CloudPlatformKeyTest(unittest.TestCase):

    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(cloud.PLATFORM_ENV_VAR, None)

    def linux(self, libc=("glibc", "2.39")):
        """Pretend to be a Linux host with the given libc."""
        for patch in (mock.patch.object(cloud.sys, "platform", "linux"),
                      mock.patch.object(cloud.platform, "libc_ver",
                                        return_value=libc)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_every_linux_builds_on_22_04(self):
        for libc in (("glibc", "2.35"), ("glibc", "2.36"),
                     ("glibc", "2.39"), ("glibc", "2.43")):
            with self.subTest(libc=libc):
                self.linux(libc)
                with self.assertNoLogs(cloud.LOGGER, "WARNING"):
                    self.assertEqual(cloud.cloud_platform_key(),
                                     "linux-22.04")

    def test_older_glibc_warns(self):
        self.linux(("glibc", "2.31"))
        with self.assertLogs(cloud.LOGGER, "WARNING") as logs:
            self.assertEqual(cloud.cloud_platform_key(), "linux-22.04")
        self.assertIn("glibc 2.31", logs.output[0])

    def test_non_glibc_warns(self):
        self.linux(("", ""))
        with self.assertLogs(cloud.LOGGER, "WARNING"):
            self.assertEqual(cloud.cloud_platform_key(), "linux-22.04")

    def test_argument_overrides(self):
        self.linux()
        self.assertEqual(cloud.cloud_platform_key("linux-latest"),
                         "linux-latest")

    def test_env_var_overrides(self):
        self.linux()
        os.environ[cloud.PLATFORM_ENV_VAR] = "linux-latest"
        self.assertEqual(cloud.cloud_platform_key(), "linux-latest")
        # The argument wins over the environment.
        self.assertEqual(cloud.cloud_platform_key("windows"), "windows")

    def test_unknown_platform_raises(self):
        with self.assertRaises(cloud.CloudCompileError):
            cloud.cloud_platform_key("linux-24.04")
        os.environ[cloud.PLATFORM_ENV_VAR] = "ubuntu"
        with self.assertRaises(cloud.CloudCompileError):
            cloud.cloud_platform_key()


if __name__ == "__main__":
    unittest.main()
