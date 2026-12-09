"""Parser and lexer tests: python3 -m unittest discover tests"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from cppgraph.lexer import lex  # noqa: E402
from cppgraph.parser import parse_text  # noqa: E402


def classes(src):
    return {"::".join(c.qual): c for c in parse_text("x.h", src).classes}


class LexerTests(unittest.TestCase):
    def test_includes_and_guards(self):
        r = lex('#pragma once\n#include "a/b.h"\n#include <vector>\n#if 0\n#include "dead.h"\n#endif\n#ifdef X\n#include "c.h"\n#endif\n')
        specs = [(i.spec, i.angled, i.conditional) for i in r.includes]
        self.assertEqual(specs, [("a/b.h", False, False), ("vector", True, False), ("c.h", False, True)])
        self.assertTrue(r.has_guard)

    def test_ifndef_guard(self):
        self.assertTrue(lex("#ifndef A_H\n#define A_H\nint x;\n#endif\n").has_guard)
        self.assertFalse(lex("int x;\n").has_guard)

    def test_comments_strings_and_numbers(self):
        r = lex('// class Fake {};\n/* class Also; */ auto s = R"(class No {};)"; int n = 1\'000\'000;')
        idents = [t[1] for t in r.tokens if t[0] == "i"]
        self.assertNotIn("Fake", idents)
        self.assertNotIn("No", idents)
        self.assertIn("n", idents)


class ParserTests(unittest.TestCase):
    def test_inheritance_and_access(self):
        c = classes("namespace P { class Base { public: virtual void f() = 0; }; class D final : public Base, private virtual Other {}; }")
        self.assertTrue(c["P::Base"].is_abstract)
        d = c["P::D"]
        self.assertEqual([(b.chain[-1], b.access, b.virtual) for b in d.bases], [("Base", "public", False), ("Other", "private", True)])

    def test_members_own_vs_refer(self):
        c = classes("class Tex; class Mat { Tex m_A; Tex* m_B; std::unique_ptr<Tex> m_C; std::shared_ptr<Tex> m_D; Tex& get(); };")
        modes = {m.name: m.mode for m in c["Mat"].members}
        self.assertEqual(modes["m_A"], "owns")
        self.assertEqual(modes["m_B"], "refers")
        self.assertEqual(modes["m_C"], "owns")
        self.assertEqual(modes["m_D"], "refers")
        self.assertNotIn("get", modes)

    def test_forward_declarations(self):
        info = parse_text("x.h", "class Scene;\nstruct Foo;\nnamespace a { class Bar; }\nfriend class Nope;\n")
        self.assertEqual(sorted("::".join(f.ctx + f.chain) for f in info.fwds), ["Foo", "Scene", "a::Bar"])

    def test_nested_and_enum(self):
        c = classes("class Window { public: struct Desc { int w; }; enum class Mode { A, B }; Desc m_Desc; };")
        self.assertIn("Window::Desc", c)
        self.assertIn("Window::Mode", c)
        self.assertEqual(c["Window::Mode"].kind, "enum")
        self.assertEqual(c["Window::Desc"].outer, ("Window",))

    def test_function_bodies_are_not_classes(self):
        c = classes("struct A { A() : x{1}, y(2) { struct Local {}; } int x, y; void f() { if (x) { y = 3; } } };")
        self.assertEqual(set(c), {"A"})

    def test_typedef_anonymous_struct(self):
        c = classes("typedef struct { int a; int b; } Pair;")
        self.assertIn("Pair", c)

    def test_templates_and_macros(self):
        c = classes("#define API __attribute__((visibility(\"default\")))\ntemplate <typename T> class API Box : public Base<T> { T m_V; };")
        self.assertIn("Box", c)
        self.assertTrue(c["Box"].is_template)
        self.assertEqual(c["Box"].bases[0].chain[-1], "Base")

    def test_out_of_line_methods(self):
        info = parse_text("Mesh.cpp", "#include \"Mesh.h\"\nvoid Mesh::Draw() { Renderer::Get().Submit(*this); }\nMesh::~Mesh() {}\n")
        self.assertEqual({(m.qualifier, m.name) for m in info.methods}, {(("Mesh",), "Draw"), (("Mesh",), "~Mesh")})

    def test_operator_members(self):
        c = classes("struct Vec; struct V { float x; Vec m_Other; V operator+(const V& o) const; "
                    "friend std::ostream& operator<<(std::ostream&, const V&); };")
        v = c["V"]
        self.assertEqual([m.name for m in v.members], ["m_Other"])  # built-in types are not connections
        self.assertEqual((v.field_count, v.method_count), (2, 1))


if __name__ == "__main__":
    unittest.main()
