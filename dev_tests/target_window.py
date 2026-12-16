# -*- coding: utf-8 -*-
"""开发期测试目标窗口：一个明确标为 Synthetic 的普通 Tk 窗口，不涉及游戏。"""
import tkinter as tk

ROOT_TITLE = "Synthetic Capture Target (Test Only)"


def main() -> None:
    root = tk.Tk()
    root.title(ROOT_TITLE)
    root.geometry("760x440+90+90")
    root.configure(bg="#102a3a")
    canvas = tk.Canvas(root, bg="#102a3a", highlightthickness=0)
    canvas.pack(fill="both", expand=True)
    canvas.create_text(
        380, 110, text="SYNTHETIC CAPTURE TARGET", fill="#ffffff",
        font=("Segoe UI", 26, "bold"),
    )
    canvas.create_text(
        380, 165, text="测试用窗口，不是《星布谷地》", fill="#9fd7ff",
        font=("Microsoft YaHei UI", 14),
    )
    for i, color in enumerate(("#f59e0b", "#22c55e", "#3b82f6", "#ef4444")):
        canvas.create_rectangle(140 + i * 120, 220, 230 + i * 120, 320, fill=color, outline="")
    root.update_idletasks()
    root.mainloop()


if __name__ == "__main__":
    main()
