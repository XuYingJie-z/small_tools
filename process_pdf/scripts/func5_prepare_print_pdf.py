# %% [markdown]
# # 提取指定页码，等比例缩放后居中放到 A4 纸上
#
# - 只修改下面 info]]] 输入数据 这里的参数即可
# - 打印时选择 A4 和“实际大小（100%）”，避免打印软件再次缩放。


# %%
# 1. 设置输入文件、页码范围、放大比例和偏移量（依赖 PyMuPDF）
from math import isfinite
from pathlib import Path

import pymupdf


# %%

## info]]] 输入数据
input_path = Path("/dssg/home/acct-bioxsyy/bioxsyy-xyj/xyj/project/organoid_scRNAseq/utils/science.adh7688.pdf")  # 相对路径以当前工作目录为准。
pages = (1, 1)  # 按 PDF 中的实际顺序从 1 开始计数，包含首尾页；设为 None 处理全部页面。
scale = 110  # 百分比，100 表示原始大小，108 表示宽和高都放大到原来的 1.08 倍。
offset_x = 0  # 水平偏移量（mm），正值向右，负值向左。
offset_y = 0  # 垂直偏移量（mm），正值向下，负值向上。

# 保存路径
output_path = input_path.with_name(input_path.stem + "_print.pdf")


if not isfinite(scale) or scale <= 0:
    raise ValueError("scale must be a finite positive number")
if not isfinite(offset_x) or not isfinite(offset_y):
    raise ValueError("offset_x and offset_y must be finite numbers")



# %%
# info]]]  A4 纸张尺寸和偏移后的页面中心。用 A4 打印不需要修改这里
mm = 72 / 25.4  # PDF 使用点（pt）作为长度单位，1 英寸 = 72 pt = 25.4 mm。
a4_width, a4_height = 210 * mm, 297 * mm
# 偏移量按最终打印尺寸计算，不随放大比例变化。
center_x = a4_width / 2 + offset_x * mm
center_y = a4_height / 2 + offset_y * mm


# %%
# 3. 逐页等比例缩放，在原文件旁另存打印版

with pymupdf.open(input_path) as source, pymupdf.open() as output:
    first, last = (1, len(source)) if pages is None else pages
    if not 1 <= first <= last <= len(source):
        raise ValueError(f"Expected 1 <= first <= last <= {len(source)}")

    # PyMuPDF 的页码从 0 开始，range 不包含右端点。
    for index in range(first - 1, last):
        page = source[index]
        if page.rotation:
            page.remove_rotation()  # 保持原来的显示方向，统一后续计算使用的坐标系。
        width = page.rect.width * scale / 100
        height = page.rect.height * scale / 100
        left, top = center_x - width / 2, center_y - height / 2
        target = pymupdf.Rect(left, top, left + width, top + height)

        sheet = output.new_page(width=a4_width, height=a4_height)
        if not target.intersects(sheet.rect):
            raise ValueError(f"Page {index + 1} is outside the paper. Check the offsets.")
        # 保留完整的目标矩形，超出 A4 的部分由纸张边界裁掉，避免缩放比例发生变化。
        # 直接嵌入原页面内容，不转换为位图，也不复制批注、表单和交互链接。
        sheet.show_pdf_page(target, source, index)

    output.save(output_path, garbage=3, deflate=True)  # 重跑会覆盖同名打印版，原始 PDF 不变。

print(f"Saved: {output_path}")
print(f"Pages: {first}-{last} ({last - first + 1} pages), A4, {scale}%")
print(f"Offset: x = {offset_x} mm, y = {offset_y} mm")
