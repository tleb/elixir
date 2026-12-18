import re
from os.path import dirname

from .utils import Filter, FilterContext, filename_without_ext_matches


# Filters for Makefile file includes like these:
# file.o
# Example: u-boot/v2023.10/source/Makefile#L1767
class MakefileOFilter(Filter):
    def check_if_applies(self, ctx) -> bool:
        return super().check_if_applies(ctx) and filename_without_ext_matches(
            ctx.filepath, {"Makefile"}
        )

    def transform_raw_code(self, ctx, code: str) -> str:
        def keep_makefileo(m):
            return f"__KEEPMAKEFILEO__{self.keep(m.group(1))}.o"

        return re.sub(
            r"(?<=\s)([-\w/]+)\.o(?!\w)(?! :?=)", keep_makefileo, code, flags=re.MULTILINE
        )

    def untransform_formatted_code(self, ctx: FilterContext, html: str) -> str:
        def replace_makefileo(m):
            w = self.kept(m.group(1))

            filedir = dirname(ctx.filepath)
            if filedir != "/":
                filedir += "/"

            npath = f"{filedir}{w}.c"
            return f'<a href="{ctx.get_absolute_source_url(npath)}">{w}.o</a>'

        return re.sub(r"__KEEPMAKEFILEO__([A-J]+)\.o", replace_makefileo, html, flags=re.MULTILINE)
