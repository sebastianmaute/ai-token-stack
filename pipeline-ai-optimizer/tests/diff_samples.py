"""Diff and source samples shared by the test modules (plain constants, not pytest fixtures)."""

DIFF = """\
diff --git a/src/app.py b/src/app.py
index 111..222 100644
--- a/src/app.py
+++ b/src/app.py
@@ -1,3 +1,4 @@
 line1
-old
+new2
+new3
 line4
"""


DELETED_THEN_ADDED = """\
diff --git a/gone.py b/gone.py
deleted file mode 100644
--- a/gone.py
+++ /dev/null
@@ -1,2 +0,0 @@
-a
-b
diff --git a/keep.py b/keep.py
--- a/keep.py
+++ b/keep.py
@@ -5,1 +5,2 @@
 ctx
+added
\\ No newline at end of file
"""


TWO_FILE_DIFF = """\
diff --git a/svc.py b/svc.py
--- a/svc.py
+++ b/svc.py
@@ -10,3 +10,3 @@
     def helper(x):
-        y = x
+        y = x + 1
         return y
@@ -14,2 +14,2 @@
     def other(self):
-        return 3
+        return 2
diff --git a/missing.txt b/missing.txt
--- a/missing.txt
+++ b/missing.txt
@@ -1,1 +1,1 @@
-old text
+new text
"""


PY_SRC = '''\
import os


def untouched():
    return 1


class Service:
    @staticmethod
    def helper(x):
        y = x + 1
        return y

    def other(self):
        return 2


CONSTANT = 3
'''
