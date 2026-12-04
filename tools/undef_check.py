"""U check: names a function reads that resolve to no module-level name and no builtin.

Usage: python3 -I undef_check.py SCRIPT
Prints a dict {function qualname: [unresolved names]}; `{}` is the pass state.
Uses `symtable`, so parameters, locals, closures and comprehension variables resolve as Python resolves them;
a name the compiler treats as global must be bound at module level (assignment, def, class, import) or be a builtin.
"""
import builtins
import sys
import symtable


def unresolved(path):
    source = open(path, encoding="utf-8").read()
    top = symtable.symtable(source, path, "exec")
    module_names = {s.get_name() for s in top.get_symbols() if s.is_assigned() or s.is_imported()
                    or s.is_namespace()}
    # A function that declares `global x` and assigns x binds a module name too.
    def global_assigned(table):
        names = set()
        for child in table.get_children():
            names |= {s.get_name() for s in child.get_symbols() if s.is_declared_global() and s.is_assigned()}
            names |= global_assigned(child)
        return names

    known = (module_names | global_assigned(top) | set(dir(builtins))
             | {"__file__", "__name__", "__doc__", "__spec__"})
    found = {}

    def walk(table, prefix):
        for child in table.get_children():
            name = f"{prefix}{child.get_name()}"
            if child.get_type() != "module":
                missing = sorted(s.get_name() for s in child.get_symbols()
                                 if s.is_referenced() and (s.is_global() or s.is_declared_global())
                                 and s.get_name() not in known)
                if missing:
                    found[name] = missing
            walk(child, name + ".")

    walk(top, "")
    return found


if __name__ == "__main__":
    print(unresolved(sys.argv[1]))
