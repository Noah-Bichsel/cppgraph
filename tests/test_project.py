"""Module-level checks on a small CMake project built in a temp folder."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


FILES = {
    "CMakeLists.txt": "cmake_minimum_required(VERSION 3.20)\nproject(demo CXX)\n"
                      "add_subdirectory(a)\nadd_subdirectory(b)\nadd_subdirectory(app)\n",
    "a/CMakeLists.txt": "add_library(a STATIC\n        include/a/A.h\n        src/A.cpp)\n"
                        "target_include_directories(a PUBLIC include)\n",
    "a/include/a/A.h": "#pragma once\nstruct A {};\n",
    "a/src/A.cpp": "#include <a/A.h>\n",
    # b builds a header that sits in a's folder.
    "b/CMakeLists.txt": "add_library(b STATIC\n        include/b/B.h\n        src/B.cpp\n"
                        "        ../a/include/a/Borrowed.h)\n"
                        "target_include_directories(b PUBLIC include ../a/include)\n"
                        "target_link_libraries(b PUBLIC a)\n",
    "b/include/b/B.h": "#pragma once\nstruct B {};\n",
    "b/src/B.cpp": "#include <b/B.h>\n",
    "a/include/a/Borrowed.h": "#pragma once\nstruct Borrowed {};\n",
    "app/CMakeLists.txt": "add_executable(app main.cpp)\ntarget_link_libraries(app PRIVATE a b)\n",
    "app/main.cpp": "#include <a/Borrowed.h>\n#include <b/B.h>\nint main() {}\n",
}


class ModuleChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.old_env = {k: os.environ.get(k) for k in ("XDG_CACHE_HOME", "XDG_CONFIG_HOME")}
        os.environ["XDG_CACHE_HOME"] = os.path.join(cls.tmp.name, "cache")
        os.environ["XDG_CONFIG_HOME"] = os.path.join(cls.tmp.name, "config")
        root = os.path.join(cls.tmp.name, "demo")
        for rel, text in FILES.items():
            path = os.path.join(root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(text)
        from cppgraph.project import Project

        project = Project(root)
        project.refresh()
        cls.model = project.model

    @classmethod
    def tearDownClass(cls):
        for k, v in cls.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        cls.tmp.cleanup()

    def insights(self, kind):
        return [i for i in self.model.insights if i.kind == kind]

    def test_borrowed_file_is_reported(self):
        found = self.insights("borrowed-file")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].nodes[:2], ["m:b", "m:a"])
        self.assertIn("f:a/include/a/Borrowed.h", found[0].nodes)
        self.assertEqual(self.model.nodes["f:a/include/a/Borrowed.h"].group, "b")

    def test_unused_link_explains_borrowed_include(self):
        found = [i for i in self.insights("unused-link") if i.nodes == ["m:app", "m:a"]]
        self.assertEqual(len(found), 1)
        self.assertIn("built by b", found[0].detail)
        self.assertIn(("app/main.cpp", 1), found[0].refs)


if __name__ == "__main__":
    unittest.main()
