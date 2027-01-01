"""One module per task of live_spec, each with a `T = Task(...)`: the project the model is given, a reference solution, the hidden
checks with the sentence that states each one, and careless variants of the reference. Nothing here is written into a work folder
except `files`."""


class Task:
    def __init__(self, name, field, prompt, files, ref, careless):
        """`ref` overlays `files`. `careless` is [(check it must fail, path, text in ref, what a careless solver writes)]."""
        self.name, self.field, self.prompt, self.files, self.ref, self.careless = name, field, prompt, files, ref, careless
        self.checks = []  # (name, quoted sentence, function): the table of checks

    def check(self, quote):
        def add(f):
            self.checks.append((f.__name__, quote, f))
            return f
        return add
