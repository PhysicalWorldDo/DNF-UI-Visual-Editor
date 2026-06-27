import os
import sys
import json
from io import BytesIO

import app_resources_rc
from PySide6.QtWidgets import (

    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QListWidget, QListWidgetItem, QSplitter, QPushButton, QLabel,
    QFileDialog, QMessageBox, QFrame, QFormLayout, QSpinBox, QDoubleSpinBox,
    QGraphicsView, QGraphicsScene, QGraphicsPixmapItem, QGraphicsObject, QGraphicsItem,
    QGraphicsTextItem, QColorDialog, QLineEdit, QSlider, QGraphicsLineItem,
    QDialog, QRadioButton, QButtonGroup, QDialogButtonBox,
    QScrollArea, QSizePolicy, QGraphicsRectItem
)
from PySide6.QtGui import QUndoStack, QUndoCommand, QTransform
from PySide6.QtGui import QPixmap, QImage, QColor, QIcon, QMouseEvent, QShortcut, QKeySequence, QFont, QPen, QPainter, QWheelEvent
from PySide6.QtCore import Qt, QSize, QThread, Signal, QPointF, QBuffer, QByteArray, QRectF, QSettings

# 尝试导入提取库
HAS_PYDNFEX = False
try:
    from pydnfex.npk import NPK
    from pydnfex.img import IMGFactory, ImageLink
    HAS_PYDNFEX = True
except ImportError as exc:
    PYDNFEX_IMPORT_ERROR = exc
    print("⚠️ 警告: 未检测到 pydnfex 库，仅展示 UI 壳子。")
else:
    PYDNFEX_IMPORT_ERROR = None


def _load_runtime_window_icon() -> QIcon:
    """从 Qt 内嵌资源加载窗口图标，避免运行时依赖外部 ico 文件。"""
    return QIcon(":/app/window_icon.ico")




def _apply_runtime_window_icon(window=None) -> bool:
    """给 QApplication / 主窗口设置运行时图标；若 ico 不存在则跳过。"""
    icon = _load_runtime_window_icon()
    if icon.isNull():
        return False

    app = QApplication.instance()
    if app is not None:
        app.setWindowIcon(icon)

    if window is not None:
        window.setWindowIcon(icon)

    return True


# ==========================================
# 工具函数：去黑底
# ==========================================

def remove_black_background(pixmap: QPixmap) -> QPixmap:
    """按像素亮度去黑底（黑色→透明），alpha = max(R,G,B)"""
    if pixmap.isNull():
        return pixmap
    image = pixmap.toImage().convertToFormat(QImage.Format.Format_ARGB32)
    for y in range(image.height()):
        for x in range(image.width()):
            c = QColor(image.pixel(x, y))
            brightness = max(c.red(), c.green(), c.blue())
            c.setAlpha(brightness)
            image.setPixel(x, y, c.rgba())
    return QPixmap.fromImage(image)

# ==========================================
# 线程加速器 
# ==========================================
class FrameLoaderThread(QThread):
    frame_ready = Signal(dict)
    loading_finished = Signal()

    def __init__(self, img_bytes):
        super().__init__()
        self.img_bytes = img_bytes
        self._is_running = True

    def run(self):
        try:
            img_obj = IMGFactory.open(BytesIO(self.img_bytes))
            for i, frame in enumerate(img_obj.images):
                if not self._is_running: return 
                current_f = frame
                if isinstance(frame, ImageLink):
                    t = getattr(frame, 'target', getattr(frame, 'link', getattr(frame, '_image', -1)))
                    if isinstance(t, int) and 0 <= t < len(img_obj.images):
                        current_f = img_obj.images[t]
                
                try: pil_img = img_obj.build(current_f)
                except: continue
                if pil_img is None: continue
                
                ox = getattr(current_f, 'x', getattr(current_f, 'pos_x', 0))
                oy = getattr(current_f, 'y', getattr(current_f, 'pos_y', 0))
                w, h = pil_img.size
                
                if pil_img.mode != "RGBA": pil_img = pil_img.convert("RGBA")
                raw_data = pil_img.tobytes("raw", "RGBA")
                qimage = QImage(raw_data, w, h, QImage.Format.Format_RGBA8888)
                
                self.frame_ready.emit({"index": i, "qimg": qimage, "x": ox, "y": oy, "w": w, "h": h})
        except Exception as e: print(f"后台解压异常: {e}")
        finally: self.loading_finished.emit()

    def stop(self): self._is_running = False

# ==========================================
# 画布组件 (图片图元 + 新增的文字图元)
# ==========================================
class CanvasItem(QGraphicsObject):
    """图片类型的图元"""
    position_changed = Signal(object)
    state_changed = Signal(object)  # 锁定/显隐状态改变时通知图层面板刷新

    def __init__(self, pixmap, npk_path, img_name, frame_idx, z_order, local_path="",
                 is_locked=False, is_visible_flag=True, remark="",
                 flip_h=False, flip_v=False, rotation_deg=0.0,
                 scale_factor=1.0, remove_black_applied=False):


        super().__init__()
        self.item_type = "image"
        self.npk_path = npk_path
        self.img_name = img_name
        self.frame_idx = frame_idx
        self.local_path = local_path  # 本地导入图片路径
        self.raw_pixmap = pixmap
        self.pixmap_item = QGraphicsPixmapItem(pixmap, self)
        self.is_locked = is_locked
        self.is_visible_flag = is_visible_flag
        # 新增属性
        self.remark = remark
        self.flip_h = flip_h
        self.flip_v = flip_v
        self.rotation_deg = rotation_deg
        self.scale_factor = scale_factor
        self.remove_black_applied = remove_black_applied



        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges)
        self.setZValue(z_order)

        # 应用初始状态
        if is_locked:
            self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable, False)
            self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, False)
        if not is_visible_flag:
            self.setVisible(False)
        # 应用初始变换
        self._apply_transform()

    def _apply_transform(self):
        """统一应用缩放/翻转/旋转变换（以图元中心为变换原点）"""
        cx = self.raw_pixmap.width() / 2.0
        cy = self.raw_pixmap.height() / 2.0
        sx = self.scale_factor * (-1.0 if self.flip_h else 1.0)
        sy = self.scale_factor * (-1.0 if self.flip_v else 1.0)
        t = QTransform()
        t.translate(cx, cy)
        t.rotate(self.rotation_deg)
        t.scale(sx, sy)
        t.translate(-cx, -cy)
        self.setTransform(t)


    def toggle_lock(self, locked=None):
        """切换或设置锁定状态"""
        self.is_locked = (not self.is_locked) if locked is None else locked
        if self.is_locked:
            self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable, False)
            self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, False)
            if self.isSelected():
                self.setSelected(False)
        else:
            self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable, True)
            self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)
        self.state_changed.emit(self)

    def toggle_visible(self, visible=None):
        """切换或设置可见性"""
        self.is_visible_flag = (not self.is_visible_flag) if visible is None else visible
        self.setVisible(self.is_visible_flag)
        if not self.is_visible_flag and self.isSelected():
            self.setSelected(False)
        self.state_changed.emit(self)

    def boundingRect(self): return self.pixmap_item.boundingRect()

    def paint(self, painter, option, widget):
        if self.isSelected():
            painter.setPen(QColor(0, 255, 255, 200))
            painter.drawRect(self.boundingRect())

    def itemChange(self, change, value):
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged:
            if not self.is_locked:
                self.position_changed.emit(self)
        return super().itemChange(change, value)

class CanvasTextItem(QGraphicsTextItem):
    """★ 新增：专门处理文字的图元 ★"""
    position_changed = Signal(object)
    state_changed = Signal(object)  # 锁定/显隐状态改变时通知图层面板刷新

    def __init__(self, text="新文字", font_size=16, color=QColor(255, 255, 255), z_order=0,
                 is_locked=False, is_visible_flag=True, remark=""):
        super().__init__(text)
        self.item_type = "text"
        self.is_locked = is_locked
        self.is_visible_flag = is_visible_flag
        self.remark = remark
        
        # 允许双击直接编辑文字
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextEditorInteraction)
        
        font = QFont("Microsoft YaHei", font_size, QFont.Weight.Bold)
        self.setFont(font)
        self.setDefaultTextColor(color)
        
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges)
        self.setZValue(z_order)
        
        # 应用初始状态
        if is_locked:
            self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable, False)
            self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, False)
            self.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        if not is_visible_flag:
            self.setVisible(False)

    def toggle_lock(self, locked=None):
        """切换或设置锁定状态"""
        self.is_locked = (not self.is_locked) if locked is None else locked
        if self.is_locked:
            self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable, False)
            self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, False)
            self.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
            if self.isSelected():
                self.setSelected(False)
        else:
            self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable, True)
            self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)
            self.setTextInteractionFlags(Qt.TextInteractionFlag.TextEditorInteraction)
        self.state_changed.emit(self)

    def toggle_visible(self, visible=None):
        """切换或设置可见性"""
        self.is_visible_flag = (not self.is_visible_flag) if visible is None else visible
        self.setVisible(self.is_visible_flag)
        if not self.is_visible_flag and self.isSelected():
            self.setSelected(False)
        self.state_changed.emit(self)

    def paint(self, painter, option, widget):
        super().paint(painter, option, widget)
        # 选中时画一个淡黄色的框，以区分图片
        if self.isSelected():
            painter.setPen(QColor(255, 200, 0, 200))
            painter.drawRect(self.boundingRect())

    def itemChange(self, change, value):
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged:
            if not self.is_locked:
                self.position_changed.emit(self)
        return super().itemChange(change, value)


def _capture_item_state(item):
    """捕获图元当前状态，用于撤销/重做"""
    state = {
        "item_type": getattr(item, "item_type", ""),
        "pos": QPointF(item.pos()),
        "z": float(item.zValue()),
        "opacity": float(item.opacity()),
        "remark": getattr(item, "remark", ""),
    }
    if state["item_type"] == "image":
        state.update({
            "raw_pixmap": QPixmap(item.raw_pixmap),
            "flip_h": bool(item.flip_h),
            "flip_v": bool(item.flip_v),
            "rotation_deg": float(item.rotation_deg),
            "scale_factor": float(getattr(item, "scale_factor", 1.0)),
            "remove_black_applied": bool(getattr(item, "remove_black_applied", False)),
        })


    elif state["item_type"] == "text":
        state.update({
            "text": item.toPlainText(),
            "font_size": int(item.font().pointSize()),
            "color": QColor(item.defaultTextColor()),
        })
    return state


def _apply_item_state(item, state):
    """将快照状态回放到图元"""
    item.setPos(state["pos"])
    item.setZValue(state["z"])
    item.setOpacity(state["opacity"])
    if hasattr(item, "remark"):
        item.remark = state.get("remark", "")

    if state["item_type"] == "image":
        item.raw_pixmap = QPixmap(state["raw_pixmap"])
        item.pixmap_item.setPixmap(item.raw_pixmap)
        item.flip_h = state["flip_h"]
        item.flip_v = state["flip_v"]
        item.rotation_deg = state["rotation_deg"]
        item.scale_factor = state.get("scale_factor", 1.0)
        item.remove_black_applied = state.get("remove_black_applied", False)
        item._apply_transform()
        item.update()


    elif state["item_type"] == "text":
        item.setPlainText(state["text"])
        font = item.font()
        font.setPointSize(state["font_size"])
        item.setFont(font)
        item.setDefaultTextColor(QColor(state["color"]))
        item.update()


def _item_states_equal(a, b):
    """比较两个图元状态是否等价（忽略微小浮点误差）"""
    if a["item_type"] != b["item_type"]:
        return False
    if abs(a["pos"].x() - b["pos"].x()) > 0.01 or abs(a["pos"].y() - b["pos"].y()) > 0.01:
        return False
    if abs(a["z"] - b["z"]) > 0.01 or abs(a["opacity"] - b["opacity"]) > 0.001:
        return False
    if a.get("remark", "") != b.get("remark", ""):
        return False

    if a["item_type"] == "image":
        if a["flip_h"] != b["flip_h"] or a["flip_v"] != b["flip_v"]:
            return False
        if abs(a["rotation_deg"] - b["rotation_deg"]) > 0.001:
            return False
        if abs(a.get("scale_factor", 1.0) - b.get("scale_factor", 1.0)) > 0.001:
            return False
        if a.get("remove_black_applied", False) != b.get("remove_black_applied", False):
            return False
        pa = a["raw_pixmap"]


        pb = b["raw_pixmap"]
        if pa.size() != pb.size() or pa.cacheKey() != pb.cacheKey():
            return False
        return True

    if a["item_type"] == "text":
        return (
            a["text"] == b["text"] and
            a["font_size"] == b["font_size"] and
            QColor(a["color"]).rgba() == QColor(b["color"]).rgba()
        )

    return True


class _DragMoveCommand(QUndoCommand):
    """专用于鼠标拖动移动的撤销命令（图元已在终点，redo 无需再移动）"""
    def __init__(self, item, old_pos, new_pos, canvas_view):
        super().__init__("拖动图元")
        self.item = item
        self.old_pos = old_pos
        self.new_pos = new_pos
        self.canvas_view = canvas_view
        self._first_redo = True  # 第一次 redo 跳过实际移动（图元已在终点）


    def redo(self):
        if self._first_redo:
            self._first_redo = False
            return
        self.item.setPos(self.new_pos)
        # 通知 inspector（如果 undo_stack 有绑定的主窗口信号则通过 selection_updated）
        self.canvas_view.selection_updated.emit()

    def undo(self):
        self.item.setPos(self.old_pos)
        self.canvas_view.selection_updated.emit()


class UICanvasView(QGraphicsView):
    selection_updated = Signal() 
    def __init__(self):
        super().__init__()
        self.scene = QGraphicsScene(self)
        self.setScene(self.scene)
        self.workspace_bg_color = QColor("#1e1e1e")
        self.canvas_bg_color = QColor("#101317")
        self.setBackgroundBrush(self.workspace_bg_color)
        self.setDragMode(QGraphicsView.DragMode.RubberBandDrag)
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self.scene.selectionChanged.connect(self.selection_updated.emit)

        
        self.scene.addLine(-20, 0, 20, 0, QColor("red"))
        self.scene.addLine(0, -20, 0, 20, QColor("red"))
        
        self._is_panning = False
        
        # 吸附相关
        self.snap_enabled = True
        self.snap_threshold = 8          # 吸附阈值（像素）
        self._snap_lines = []            # 当前显示的辅助线列表
        self._dragging_item = None       # 当前正在拖动的图元
        self._drag_start_scene_pos = None
        self.undo_stack = None           # 主窗口初始化后设置

        # Blender 风格变换模式
        self._rotate_mode = False        # 是否处于旋转模式
        self._rotate_item = None         # 旋转目标图元
        self._rotate_origin = None       # 旋转基准点（视口坐标，QPointF）
        self._rotate_start_deg = 0.0     # 进入旋转时图元的初始角度
        self._rotate_start_angle = 0.0   # 进入旋转时鼠标相对基准的角度
        self._rotate_cursor_pos = QPointF(0, 0)  # 旋转模式下当前鼠标视口坐标
        self._rotate_start_state = None

        self._scale_mode = False         # 是否处于缩放模式
        self._scale_item = None          # 缩放目标图元
        self._scale_origin = None        # 缩放基准点（视口坐标，QPointF）
        self._scale_start_distance = 1.0 # 进入缩放时鼠标距中心的初始距离
        self._scale_start_factor = 1.0   # 进入缩放时图元初始缩放值
        self._scale_cursor_pos = QPointF(0, 0)
        self._scale_start_state = None

        self.host_window = None          # 主窗口引用，用于提交撤销命令
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)  # 确保能接收键盘事件

        # 画布大小边框（默认 1920×1080）
        self.canvas_w = 1920
        self.canvas_h = 1080
        self.canvas_fill_item = QGraphicsRectItem(0, 0, self.canvas_w, self.canvas_h)
        self.canvas_fill_item.setPen(QPen(QColor(0, 0, 0, 0), 0))
        self.canvas_fill_item.setBrush(self.canvas_bg_color)
        self.canvas_fill_item.setZValue(-2)
        self.canvas_fill_item.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, False)
        self.canvas_fill_item.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable, False)
        self.scene.addItem(self.canvas_fill_item)

        self.canvas_border_item = QGraphicsRectItem(0, 0, self.canvas_w, self.canvas_h)
        border_pen = QPen(QColor(80, 160, 255, 180), 2, Qt.PenStyle.DashLine)
        self.canvas_border_item.setPen(border_pen)
        self.canvas_border_item.setBrush(Qt.BrushStyle.NoBrush)
        self.canvas_border_item.setZValue(-1)
        self.canvas_border_item.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, False)
        self.canvas_border_item.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable, False)
        self.scene.addItem(self.canvas_border_item)

    def set_workspace_background(self, color):
        """设置工作区背景色（画布外层区域）"""
        qcolor = QColor(color)
        if not qcolor.isValid():
            return
        self.workspace_bg_color = qcolor
        self.setBackgroundBrush(qcolor)

    def set_canvas_background(self, color):
        """设置画布背景色（虚线边框内部区域）"""
        qcolor = QColor(color)
        if not qcolor.isValid():
            return
        self.canvas_bg_color = qcolor
        self.canvas_fill_item.setBrush(qcolor)

    def set_canvas_size(self, w: int, h: int):
        """更新画布大小及边框"""
        self.canvas_w = w
        self.canvas_h = h
        self.canvas_fill_item.setRect(0, 0, w, h)
        self.canvas_border_item.setRect(0, 0, w, h)


    def reset_zoom(self):
        """重置缩放到 100%"""
        self.resetTransform()

    def fit_in_view_canvas(self):
        """将画布边框适应到视口"""
        self.fitInView(self.canvas_border_item, Qt.AspectRatioMode.KeepAspectRatio)

    def _get_snap_candidates(self, exclude_item):
        """获取参与吸附计算的图元列表（排除自身和隐藏图元；锁定图元可作为参考基准）"""
        candidates = []
        for item in self.scene.items():
            if item is exclude_item:
                continue
            if not isinstance(item, (CanvasItem, CanvasTextItem)):
                continue
            if not getattr(item, "is_visible_flag", True):
                continue
            candidates.append(item)
        return candidates

    def _get_item_edges(self, item):
        """获取图元的场景坐标下的4条边（left, right, top, bottom 中心）"""
        r = item.boundingRect()
        pos = item.pos()
        left   = pos.x() + r.left()
        right  = pos.x() + r.right()
        top    = pos.y() + r.top()
        bottom = pos.y() + r.bottom()
        cx = (left + right) / 2
        cy = (top + bottom) / 2
        return {"left": left, "right": right, "top": top, "bottom": bottom, "cx": cx, "cy": cy}

    def _clear_snap_lines(self):
        """清除所有吸附辅助线"""
        for line in self._snap_lines:
            self.scene.removeItem(line)
        self._snap_lines.clear()
        self.scene.update()  # 强制刷新场景，消除缩放状态下的辅助线残影

    def _draw_snap_line(self, x1, y1, x2, y2):
        """绘制一条青色吸附辅助线"""
        pen = QPen(QColor(0, 255, 200, 220), 1, Qt.PenStyle.DashLine)
        line = QGraphicsLineItem(x1, y1, x2, y2)
        line.setPen(pen)
        line.setZValue(99999)
        self.scene.addItem(line)
        self._snap_lines.append(line)

    def _apply_snap(self, item, new_pos):
        """核心吸附计算：返回修正后的位置，并绘制辅助线（含画布边缘吸附）"""
        self._clear_snap_lines()
        if not self.snap_enabled:
            return new_pos

        r = item.boundingRect()
        # 当前图元在新位置的边缘
        il = new_pos.x() + r.left()
        ir = new_pos.x() + r.right()
        it = new_pos.y() + r.top()
        ib = new_pos.y() + r.bottom()
        icx = (il + ir) / 2
        icy = (it + ib) / 2

        snap_x = None  # 水平方向的修正量
        snap_y = None  # 垂直方向的修正量
        best_dx = self.snap_threshold + 1
        best_dy = self.snap_threshold + 1
        snap_x_val = None
        snap_y_val = None

        # --- 图元间吸附 ---
        for other in self._get_snap_candidates(item):
            e = self._get_item_edges(other)
            for my_edge in [il, ir, icx]:
                for other_edge in [e["left"], e["right"], e["cx"]]:
                    dx = abs(my_edge - other_edge)
                    if dx < best_dx:
                        best_dx = dx
                        snap_x_val = other_edge - (my_edge - new_pos.x())
                        snap_x = (other_edge, e["top"] - 20, other_edge, e["bottom"] + 20)
            for my_edge in [it, ib, icy]:
                for other_edge in [e["top"], e["bottom"], e["cy"]]:
                    dy = abs(my_edge - other_edge)
                    if dy < best_dy:
                        best_dy = dy
                        snap_y_val = other_edge - (my_edge - new_pos.y())
                        snap_y = (e["left"] - 20, other_edge, e["right"] + 20, other_edge)

        # --- 画布边缘吸附 ---
        cw, ch = float(self.canvas_w), float(self.canvas_h)
        canvas_xs = [0.0, cw, cw / 2.0]
        canvas_ys = [0.0, ch, ch / 2.0]
        for my_edge in [il, ir, icx]:
            for other_edge in canvas_xs:
                dx = abs(my_edge - other_edge)
                if dx < best_dx:
                    best_dx = dx
                    snap_x_val = other_edge - (my_edge - new_pos.x())
                    snap_x = (other_edge, -20, other_edge, ch + 20)
        for my_edge in [it, ib, icy]:
            for other_edge in canvas_ys:
                dy = abs(my_edge - other_edge)
                if dy < best_dy:
                    best_dy = dy
                    snap_y_val = other_edge - (my_edge - new_pos.y())
                    snap_y = (-20, other_edge, cw + 20, other_edge)

        result_x = snap_x_val if best_dx <= self.snap_threshold else new_pos.x()
        result_y = snap_y_val if best_dy <= self.snap_threshold else new_pos.y()

        # 绘制辅助线
        if best_dx <= self.snap_threshold and snap_x:
            self._draw_snap_line(*snap_x)
        if best_dy <= self.snap_threshold and snap_y:
            self._draw_snap_line(*snap_y)

        return QPointF(result_x, result_y)

    def mousePressEvent(self, event: QMouseEvent):
        # 变换模式：左键确认，右键取消
        if self._rotate_mode or self._scale_mode:
            if event.button() == Qt.MouseButton.LeftButton:
                if self._rotate_mode:
                    self._exit_rotate_mode(confirm=True)
                else:
                    self._exit_scale_mode(confirm=True)
            elif event.button() == Qt.MouseButton.RightButton:
                if self._rotate_mode:
                    self._exit_rotate_mode(confirm=False)
                else:
                    self._exit_scale_mode(confirm=False)
            event.accept()
            return
        if event.button() == Qt.MouseButton.MiddleButton:
            self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
            self._is_panning = True
            fake_event = QMouseEvent(event.type(), event.pos(), Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, event.modifiers())
            super().mousePressEvent(fake_event)
        else:
            # 记录拖动开始的图元
            if event.button() == Qt.MouseButton.LeftButton:
                item = self.itemAt(event.pos())
                # 找到顶层的 CanvasItem 或 CanvasTextItem
                while item and not isinstance(item, (CanvasItem, CanvasTextItem)):
                    item = item.parentItem()
                if item and not getattr(item, "is_locked", False):
                    self._dragging_item = item
                    self._drag_start_scene_pos = item.pos()
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent):
        import math

        # 旋转模式：实时计算角度差并更新图元旋转
        if self._rotate_mode and self._rotate_item:
            p = event.pos()
            self._rotate_cursor_pos = QPointF(p.x(), p.y())
            dx = self._rotate_cursor_pos.x() - self._rotate_origin.x()
            dy = self._rotate_cursor_pos.y() - self._rotate_origin.y()
            current_angle = math.degrees(math.atan2(dy, dx))
            delta = current_angle - self._rotate_start_angle
            new_deg = (self._rotate_start_deg + delta) % 360.0
            self._rotate_item.rotation_deg = new_deg
            self._rotate_item._apply_transform()
            self.selection_updated.emit()
            self.viewport().update()
            event.accept()
            return

        # 缩放模式：按鼠标到中心的距离进行等比缩放
        if self._scale_mode and self._scale_item:
            p = event.pos()
            self._scale_cursor_pos = QPointF(p.x(), p.y())
            dx = self._scale_cursor_pos.x() - self._scale_origin.x()
            dy = self._scale_cursor_pos.y() - self._scale_origin.y()
            current_distance = math.hypot(dx, dy)
            ratio = current_distance / max(self._scale_start_distance, 1.0)
            self._scale_item.scale_factor = max(0.05, min(20.0, self._scale_start_factor * ratio))
            self._scale_item._apply_transform()
            self.selection_updated.emit()
            self.viewport().update()
            event.accept()
            return

        super().mouseMoveEvent(event)
        # 吸附：仅在左键拖动且有图元时生效
        if (self.snap_enabled and self._dragging_item and
                event.buttons() & Qt.MouseButton.LeftButton and
                not self._is_panning):
            snapped_pos = self._apply_snap(self._dragging_item, self._dragging_item.pos())
            if (abs(snapped_pos.x() - self._dragging_item.pos().x()) > 0.1 or
                    abs(snapped_pos.y() - self._dragging_item.pos().y()) > 0.1):
                self._dragging_item.setPos(snapped_pos)
        elif not (event.buttons() & Qt.MouseButton.LeftButton):
            self._clear_snap_lines()

    def keyPressEvent(self, event):
        """Esc 取消旋转/缩放模式"""
        if event.key() == Qt.Key.Key_Escape:
            if self._rotate_mode:
                self._exit_rotate_mode(confirm=False)
                event.accept()
                return
            if self._scale_mode:
                self._exit_scale_mode(confirm=False)
                event.accept()
                return
        super().keyPressEvent(event)


    def mouseReleaseEvent(self, event: QMouseEvent):
        if self._is_panning:
            fake_event = QMouseEvent(event.type(), event.pos(), Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, event.modifiers())
            super().mouseReleaseEvent(fake_event)
            self.setDragMode(QGraphicsView.DragMode.RubberBandDrag)
            self._is_panning = False
        else:
            super().mouseReleaseEvent(event)
            # 若图元实际发生了位移，记录到 undo_stack
            if (self._dragging_item and self._drag_start_scene_pos is not None
                    and self.undo_stack is not None):
                end_pos = self._dragging_item.pos()
                if (abs(end_pos.x() - self._drag_start_scene_pos.x()) > 0.5 or
                        abs(end_pos.y() - self._drag_start_scene_pos.y()) > 0.5):
                    self.undo_stack.push(_DragMoveCommand(self._dragging_item,
                                                          self._drag_start_scene_pos,
                                                          end_pos, self))
        self._dragging_item = None
        self._drag_start_scene_pos = None
        self._clear_snap_lines()

    def wheelEvent(self, event: QWheelEvent):
        """Ctrl + 滚轮：缩放画布；普通滚轮：保持原生滚动"""
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            factor = 1.15 if event.angleDelta().y() > 0 else 1.0 / 1.15
            self.scale(factor, factor)
            event.accept()
        else:
            super().wheelEvent(event)

    # ---- Blender 风格变换模式 ----
    @staticmethod
    def _make_transform_cursor() -> "QCursor":
        """生成 Blender 风格的斜向双箭头光标（旋转/缩放共用）"""
        from PySide6.QtGui import QCursor
        import math

        size = 32
        px = QPixmap(size, size)
        px.fill(Qt.GlobalColor.transparent)
        p = QPainter(px)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        start = QPointF(8, 8)
        end = QPointF(24, 24)

        shadow_pen = QPen(QColor(0, 0, 0, 180), 3.2)
        shadow_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(shadow_pen)
        p.drawLine(start + QPointF(1, 1), end + QPointF(1, 1))

        pen = QPen(QColor(255, 255, 255), 2.2)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawLine(start, end)

        def draw_arrow_head(tip: QPointF, angle_deg: float, length: float = 6.0):
            rad = math.radians(angle_deg)
            for delta in (-28.0, 28.0):
                wing = math.radians(angle_deg + delta)
                pt = QPointF(
                    tip.x() - length * math.cos(wing),
                    tip.y() - length * math.sin(wing)
                )
                p.drawLine(tip, pt)

        draw_arrow_head(end, 45.0)
        draw_arrow_head(start, 225.0)
        p.end()
        return QCursor(px, size // 2, size // 2)

    def _enable_transform_cursor(self):
        cursor = self._make_transform_cursor()
        self.setCursor(cursor)
        self.viewport().setCursor(cursor)
        self.viewport().grabMouse()
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.viewport().update()

    def _disable_transform_cursor(self):
        self.viewport().releaseMouse()
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.viewport().setCursor(Qt.CursorShape.ArrowCursor)
        self.setDragMode(QGraphicsView.DragMode.RubberBandDrag)
        self.viewport().update()

    def _commit_transform_change(self, item, before_state, description: str):
        if self.host_window and self.undo_stack is not None:
            self.host_window.commit_item_state_change(item, before_state, description)
        else:
            self.selection_updated.emit()

    def enter_rotate_mode(self, item):
        """进入旋转模式：以图元中心为基准，鼠标移动决定旋转角度"""
        if self._scale_mode:
            self._exit_scale_mode(confirm=False)
        if not item or getattr(item, "item_type", "") != "image":
            return
        if getattr(item, "is_locked", False):
            return
        import math
        from PySide6.QtGui import QCursor as _QCursor

        self.setFocus()
        self._rotate_item = item
        self._rotate_mode = True
        self._rotate_start_state = _capture_item_state(item)
        self._rotate_start_deg = item.rotation_deg

        scene_center = item.mapToScene(item.boundingRect().center())
        origin_pt = self.mapFromScene(scene_center)
        self._rotate_origin = QPointF(origin_pt.x(), origin_pt.y())

        global_pos = _QCursor.pos()
        vp_pt = self.mapFromGlobal(global_pos)
        self._rotate_cursor_pos = QPointF(vp_pt.x(), vp_pt.y())

        dx = self._rotate_cursor_pos.x() - self._rotate_origin.x()
        dy = self._rotate_cursor_pos.y() - self._rotate_origin.y()
        self._rotate_start_angle = math.degrees(math.atan2(dy, dx))

        self._enable_transform_cursor()

    def _exit_rotate_mode(self, confirm: bool):
        """退出旋转模式：confirm=True 保留角度，False 恢复原角度"""
        if not self._rotate_mode:
            return
        item = self._rotate_item
        start_state = self._rotate_start_state

        if item and start_state and not confirm:
            _apply_item_state(item, start_state)

        self._rotate_mode = False
        self._rotate_item = None
        self._rotate_origin = None
        self._rotate_start_state = None
        self._rotate_cursor_pos = QPointF(0, 0)
        self._disable_transform_cursor()

        if item:
            if confirm and start_state:
                self._commit_transform_change(item, start_state, "旋转图元")
            else:
                self.selection_updated.emit()
        self.viewport().update()

    def enter_scale_mode(self, item):
        """进入缩放模式：以图元中心为基准，鼠标距离决定等比缩放"""
        if self._rotate_mode:
            self._exit_rotate_mode(confirm=False)
        if not item or getattr(item, "item_type", "") != "image":
            return
        if getattr(item, "is_locked", False):
            return
        import math
        from PySide6.QtGui import QCursor as _QCursor

        self.setFocus()
        self._scale_item = item
        self._scale_mode = True
        self._scale_start_state = _capture_item_state(item)
        self._scale_start_factor = getattr(item, "scale_factor", 1.0)

        scene_center = item.mapToScene(item.boundingRect().center())
        origin_pt = self.mapFromScene(scene_center)
        self._scale_origin = QPointF(origin_pt.x(), origin_pt.y())

        global_pos = _QCursor.pos()
        vp_pt = self.mapFromGlobal(global_pos)
        self._scale_cursor_pos = QPointF(vp_pt.x(), vp_pt.y())

        dx = self._scale_cursor_pos.x() - self._scale_origin.x()
        dy = self._scale_cursor_pos.y() - self._scale_origin.y()
        self._scale_start_distance = max(1.0, math.hypot(dx, dy))

        self._enable_transform_cursor()

    def _exit_scale_mode(self, confirm: bool):
        """退出缩放模式：confirm=True 保留缩放，False 恢复原始缩放"""
        if not self._scale_mode:
            return
        item = self._scale_item
        start_state = self._scale_start_state

        if item and start_state and not confirm:
            _apply_item_state(item, start_state)

        self._scale_mode = False
        self._scale_item = None
        self._scale_origin = None
        self._scale_start_state = None
        self._scale_cursor_pos = QPointF(0, 0)
        self._disable_transform_cursor()

        if item:
            if confirm and start_state:
                self._commit_transform_change(item, start_state, "缩放图元")
            else:
                self.selection_updated.emit()
        self.viewport().update()

    def drawForeground(self, painter: QPainter, rect):
        """覆盖前景：旋转/缩放模式下绘制从物体中心到鼠标的 Blender 风格虚线"""
        super().drawForeground(painter, rect)

        if self._rotate_mode and self._rotate_origin is not None:
            origin = self._rotate_origin
            cursor = self._rotate_cursor_pos
        elif self._scale_mode and self._scale_origin is not None:
            origin = self._scale_origin
            cursor = self._scale_cursor_pos
        else:
            return

        painter.save()
        painter.resetTransform()  # 切换到视口（像素）坐标系

        ox = origin.x()
        oy = origin.y()
        mx = cursor.x()
        my = cursor.y()

        pen_line = QPen(QColor(255, 255, 255, 220), 1.2, Qt.PenStyle.DashLine)
        pen_line.setDashPattern([6, 4])
        painter.setPen(pen_line)
        painter.drawLine(QPointF(ox, oy), QPointF(mx, my))

        pen_center = QPen(QColor(255, 200, 50, 240), 1.8)
        painter.setPen(pen_center)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(QPointF(ox, oy), 7.0, 7.0)
        painter.drawLine(QPointF(ox - 10, oy), QPointF(ox + 10, oy))
        painter.drawLine(QPointF(ox, oy - 10), QPointF(ox, oy + 10))

        pen_dot = QPen(QColor(255, 255, 255, 180), 1.2)
        painter.setPen(pen_dot)
        painter.setBrush(QColor(255, 255, 255, 120))
        painter.drawEllipse(QPointF(mx, my), 3.0, 3.0)

        painter.restore()







    def add_ui_part(self, pixmap, npk_path, img_name, frame_idx, x, y, z_order=None, opacity=100,
                    local_path="", is_locked=False, is_visible_flag=True, remark="",
                    flip_h=False, flip_v=False, rotation_deg=0.0,
                    scale_factor=1.0, remove_black_applied=False):

        if z_order is None:
            z_order = len(self.scene.items())
        item = CanvasItem(pixmap, npk_path, img_name, frame_idx, z_order, local_path=local_path,
                          is_locked=is_locked, is_visible_flag=is_visible_flag, remark=remark,
                          flip_h=flip_h, flip_v=flip_v, rotation_deg=rotation_deg,
                          scale_factor=scale_factor, remove_black_applied=remove_black_applied)


        item.setPos(x, y)
        item.setOpacity(opacity / 100.0)
        self.scene.addItem(item)
        return item
        
    def add_text_part(self, text, font_size, color, x, y, z_order=None, opacity=100,
                      is_locked=False, is_visible_flag=True, remark=""):
        if z_order is None:
            z_order = len(self.scene.items())
        item = CanvasTextItem(text, font_size, color, z_order,
                              is_locked=is_locked, is_visible_flag=is_visible_flag, remark=remark)
        item.setPos(x, y)
        item.setOpacity(opacity / 100.0)
        self.scene.addItem(item)
        return item

    def clear_ui_parts(self):
        for item in list(self.scene.items()):
            if isinstance(item, CanvasItem) or isinstance(item, CanvasTextItem):
                self.scene.removeItem(item)


# ==========================================
# 图层面板组件
# ==========================================
class LayerRowWidget(QWidget):
    """图层列表中每一行的自定义 Widget（眼睛 + 名称 + 锁按钮）"""
    eye_toggled = Signal(object)    # 参数：图元
    lock_toggled = Signal(object)   # 参数：图元
    remark_changed = Signal(object, str)  # 参数：图元, 新备注

    def __init__(self, item, parent=None):
        super().__init__(parent)
        self.canvas_item = item
        layout = QHBoxLayout(self)
        layout.setContentsMargins(2, 1, 2, 1)
        layout.setSpacing(3)

        self.btn_eye = QPushButton()
        self.btn_eye.setFixedSize(22, 22)
        self.btn_eye.setFlat(True)
        self.btn_eye.setToolTip("显示/隐藏")
        self.btn_eye.clicked.connect(lambda: self.eye_toggled.emit(self.canvas_item))

        # 缩略图
        self.lbl_thumb = QLabel()
        self.lbl_thumb.setFixedSize(28, 28)
        self.lbl_thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_thumb.setStyleSheet("background: #1a2030; border: 1px solid #2d3743; border-radius: 2px;")

        self.lbl_name = QLabel()
        self.lbl_name.setMinimumWidth(60)

        # 内联备注编辑框（默认隐藏）
        self.edit_inline = QLineEdit()
        self.edit_inline.setMinimumWidth(60)
        self.edit_inline.setStyleSheet(
            "background: #1a2030; border: 1px solid #38bdf8; color: white; font-size: 11px; padding: 1px 3px;"
        )
        self.edit_inline.hide()
        self.edit_inline.returnPressed.connect(self._commit_inline_edit)
        self.edit_inline.editingFinished.connect(self._commit_inline_edit)

        self.btn_lock = QPushButton()
        self.btn_lock.setFixedSize(22, 22)
        self.btn_lock.setFlat(True)
        self.btn_lock.setToolTip("锁定/解锁")
        self.btn_lock.clicked.connect(lambda: self.lock_toggled.emit(self.canvas_item))

        layout.addWidget(self.btn_eye)
        layout.addWidget(self.lbl_thumb)
        layout.addWidget(self.lbl_name, 1)
        layout.addWidget(self.edit_inline, 1)
        layout.addWidget(self.btn_lock)

        self.refresh()

    def mouseDoubleClickEvent(self, event):
        """双击行进入备注内联编辑"""
        self._start_inline_edit()
        event.accept()

    def _start_inline_edit(self):
        """显示内联编辑框，预填当前备注"""
        current_remark = getattr(self.canvas_item, "remark", "")
        self.edit_inline.blockSignals(True)
        self.edit_inline.setText(current_remark)
        self.edit_inline.blockSignals(False)
        self.lbl_name.hide()
        self.edit_inline.show()
        self.edit_inline.setFocus()
        self.edit_inline.selectAll()

    def _commit_inline_edit(self):
        """提交内联编辑，保存备注并还原显示"""
        if not self.edit_inline.isVisible():
            return
        new_remark = self.edit_inline.text().strip()
        self.edit_inline.hide()
        self.lbl_name.show()
        # 更新图元备注
        self.canvas_item.remark = new_remark
        self.remark_changed.emit(self.canvas_item, new_remark)
        self.refresh()

    def refresh(self):
        item = self.canvas_item
        # 眼睛按钮
        is_vis = getattr(item, "is_visible_flag", True)
        self.btn_eye.setText("👁" if is_vis else "🚫")
        # 锁按钮
        is_locked = getattr(item, "is_locked", False)
        self.btn_lock.setText("🔓" if not is_locked else "🔒")
        # 备注
        remark = getattr(item, "remark", "")
        # 名称与颜色
        if getattr(item, "item_type", "") == "image":
            img_name = getattr(item, "img_name", "图片")
            frame_idx = getattr(item, "frame_idx", 0)
            if item.local_path:
                display_name = os.path.basename(item.local_path)
                full_info = f"本地文件: {item.local_path}"
                frame_label = "本地"
            else:
                display_name = os.path.basename(img_name) if img_name else "图片"
                full_info = f"IMG: {img_name}"
                frame_label = f"F{frame_idx}"
            label = remark if remark else f"{display_name} [{frame_label}]"
            name = f"🖼 {label}"
            # 缩略图
            raw_pm = getattr(item, "raw_pixmap", None)
            if raw_pm and not raw_pm.isNull():
                thumb = raw_pm.scaled(26, 26, Qt.AspectRatioMode.KeepAspectRatio,
                                      Qt.TransformationMode.SmoothTransformation)
                self.lbl_thumb.setPixmap(thumb)
                buf = QBuffer()
                buf.open(QBuffer.OpenModeFlag.WriteOnly)
                preview = raw_pm.scaled(150, 150, Qt.AspectRatioMode.KeepAspectRatio,
                                        Qt.TransformationMode.SmoothTransformation)
                preview.save(buf, "PNG")
                b64 = bytes(buf.data().toBase64()).decode("ascii")
                buf.close()
                tooltip_html = (
                    f"<b>{label}</b><br>"
                    f"{full_info}<br>"
                    f"帧: {frame_label}<br>"
                    f"尺寸: {raw_pm.width()}×{raw_pm.height()}<br><br>"
                    f"<img src='data:image/png;base64,{b64}'>"
                )
                self.setToolTip(tooltip_html)
            else:
                self.lbl_thumb.setText("🖼")
                self.lbl_thumb.setStyleSheet("background: #1a2030; border: 1px solid #2d3743; border-radius: 2px; color: #888; font-size: 14px;")
                self.setToolTip(f"<b>{label}</b><br>{full_info}<br>帧: {frame_label}")
        else:
            plain = item.toPlainText()
            label = remark if remark else plain[:15]
            name = f"🅰 {label}"
            self.lbl_thumb.setText("A")
            self.lbl_thumb.setStyleSheet("background: #1a2030; border: 1px solid #2d3743; border-radius: 2px; color: #aaa; font-size: 12px; font-weight: bold;")
            self.setToolTip(f"<b>文字图层</b><br>{plain}")
        self.lbl_name.setText(name)
        color = "#aaaaaa" if is_locked else ("#e5e7eb" if is_vis else "#666666")
        self.lbl_name.setStyleSheet(f"color: {color}; font-size: 11px;")


class LayerPanel(QListWidget):
    """图层面板：显示画布所有图元，支持眼睛/锁、双向选中同步"""

    def __init__(self, canvas_view: "UICanvasView", parent=None):
        super().__init__(parent)
        self.canvas_view = canvas_view
        self._syncing = False  # 防止双向同步死循环

        self.setDragDropMode(QListWidget.DragDropMode.InternalMove)
        self.setSelectionMode(QListWidget.SelectionMode.SingleSelection)
        self.setFixedHeight(160)
        self.setStyleSheet("""
            QListWidget { background: #111820; border: 1px solid #2d3743; }
            QListWidget::item { border-bottom: 1px solid #1f272e; padding: 0; }
            QListWidget::item:selected { background: #0369a1; }
        """)

        # 画布选中变化 → 图层面板高亮
        self.canvas_view.selection_updated.connect(self._sync_selection_from_canvas)
        # 图层面板行点击 → 画布选中
        self.currentRowChanged.connect(self._sync_selection_to_canvas)
        # 拖拽排序后更新 Z 值
        self.model().rowsMoved.connect(self._on_rows_moved)

    def refresh(self):
        """重建图层列表（画布图元增删后调用）"""
        self._syncing = True
        self.clear()

        # 按 Z 值从高到低排列（Z高的在上方，视觉上对应PS图层）
        items = [i for i in self.canvas_view.scene.items()
                 if isinstance(i, (CanvasItem, CanvasTextItem))]
        items.sort(key=lambda i: i.zValue(), reverse=True)

        for canvas_item in items:
            row_widget = LayerRowWidget(canvas_item)
            row_widget.eye_toggled.connect(self._on_eye_toggled)
            row_widget.lock_toggled.connect(self._on_lock_toggled)
            row_widget.remark_changed.connect(self._on_remark_changed)

            list_item = QListWidgetItem(self)
            list_item.setSizeHint(row_widget.sizeHint())
            list_item.setData(Qt.ItemDataRole.UserRole, canvas_item)
            self.addItem(list_item)
            self.setItemWidget(list_item, row_widget)

        self._syncing = False
        self._sync_selection_from_canvas()

    def _refresh_row(self, canvas_item):
        """只刷新某个图元对应行的显示（状态变化时）"""
        for i in range(self.count()):
            it = self.item(i)
            if it.data(Qt.ItemDataRole.UserRole) is canvas_item:
                w = self.itemWidget(it)
                if w:
                    w.refresh()
                break

    def _on_eye_toggled(self, canvas_item):
        canvas_item.toggle_visible()
        # state_changed 信号会触发 _refresh_row 局部刷新，此处无需重复调用

    def _on_lock_toggled(self, canvas_item):
        canvas_item.toggle_lock()
        # state_changed 信号会触发 _refresh_row 局部刷新，此处无需重复调用

    def _on_remark_changed(self, canvas_item, new_remark):
        """图层行内联编辑备注后，同步到主窗口右侧属性面板"""
        # 找到父主窗口，刷新 edit_remark
        win = self.window()
        if hasattr(win, "edit_remark"):
            selected = self.canvas_view.scene.selectedItems()
            if selected and selected[0] is canvas_item:
                win.edit_remark.blockSignals(True)
                win.edit_remark.setText(new_remark)
                win.edit_remark.blockSignals(False)

    def _sync_selection_from_canvas(self):
        """画布选中变化 → 图层面板高亮"""
        if self._syncing:
            return
        self._syncing = True
        selected = self.canvas_view.scene.selectedItems()
        self.clearSelection()
        if selected:
            target = selected[0]
            for i in range(self.count()):
                it = self.item(i)
                if it.data(Qt.ItemDataRole.UserRole) is target:
                    self.setCurrentItem(it)
                    break
        self._syncing = False

    def _sync_selection_to_canvas(self, row):
        """图层面板点击 → 画布选中"""
        if self._syncing or row < 0:
            return
        self._syncing = True
        it = self.item(row)
        if it:
            canvas_item = it.data(Qt.ItemDataRole.UserRole)
            if canvas_item and not getattr(canvas_item, "is_locked", False):
                self.canvas_view.scene.clearSelection()
                canvas_item.setSelected(True)
        self._syncing = False

    def _on_rows_moved(self, *args):
        """拖拽排序后按新顺序重新分配 Z 值"""
        total = self.count()
        for i in range(total):
            it = self.item(i)
            if it:
                canvas_item = it.data(Qt.ItemDataRole.UserRole)
                if canvas_item:
                    canvas_item.setZValue(total - 1 - i)


# ==========================================
# 撤销命令
# ==========================================
class AddItemCommand(QUndoCommand):
    """撤销：添加图元"""
    def __init__(self, window, item, description="添加图元"):
        super().__init__(description)
        self.window = window
        self.item = item

    def redo(self):
        self.window.canvas_view.scene.addItem(self.item)
        self.window.refresh_layer_panel()

    def undo(self):
        self.window.canvas_view.scene.removeItem(self.item)
        self.window.update_inspector()
        self.window.refresh_layer_panel()


class RemoveItemsCommand(QUndoCommand):
    """撤销：删除图元（支持批量）"""
    def __init__(self, window, items, description="删除图元"):
        super().__init__(description)
        self.window = window
        self.items = list(items)

    def redo(self):
        for item in self.items:
            self.window.canvas_view.scene.removeItem(item)
        self.window.update_inspector()
        self.window.refresh_layer_panel()

    def undo(self):
        for item in self.items:
            self.window.canvas_view.scene.addItem(item)
        self.window.refresh_layer_panel()


class MoveItemsCommand(QUndoCommand):
    """撤销：移动图元（支持批量）"""
    def __init__(self, window, moves, description="移动图元"):
        super().__init__(description)
        self.window = window
        # moves: list of (item, old_pos, new_pos)
        self.moves = moves

    def redo(self):
        for item, _, new_pos in self.moves:
            item.setPos(new_pos)
        self.window.update_inspector()

    def undo(self):
        for item, old_pos, _ in self.moves:
            item.setPos(old_pos)
        self.window.update_inspector()


class ItemStateCommand(QUndoCommand):
    """撤销：单个图元状态变更（旋转/缩放/镜像/去黑底/文字等）"""
    def __init__(self, window, item, old_state, new_state, description="图元变更"):
        super().__init__(description)
        self.window = window
        self.item = item
        self.old_state = old_state
        self.new_state = new_state

    def redo(self):
        _apply_item_state(self.item, self.new_state)
        self.window.update_inspector()
        self.window.refresh_layer_panel()

    def undo(self):
        _apply_item_state(self.item, self.old_state)
        self.window.update_inspector()
        self.window.refresh_layer_panel()


# ==========================================
# 主窗口
# ==========================================
class UIComposerWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        _apply_runtime_window_icon(self)
        self.setWindowTitle("DNF合成天下可视化编辑器")
        self.resize(1400, 850)
        self.apply_dark_style()

        
        self.loaded_npks = {}  
        self.current_frames_data = [] 
        self.loader_thread = None
        self.undo_stack = QUndoStack(self)
        self.frame_preview_bg_color = QColor("#1e1e1e")
        # 接受拖放文件
        self.setAcceptDrops(True)

        self.init_ui()
        self.setup_shortcuts()
        self.apply_background_settings(self._load_global_background_settings(), persist_global=False)


    def setup_shortcuts(self):
        QShortcut(QKeySequence("Ctrl+Z"), self).activated.connect(self.undo_stack.undo)
        QShortcut(QKeySequence("Ctrl+Y"), self).activated.connect(self.undo_stack.redo)
        QShortcut(QKeySequence("Ctrl+D"), self).activated.connect(self.duplicate_selected)
        QShortcut(QKeySequence(Qt.Key.Key_Delete), self).activated.connect(self.delete_selected_items)
        QShortcut(QKeySequence(Qt.Key.Key_Up), self).activated.connect(lambda: self.nudge_selected(0, -1))
        QShortcut(QKeySequence(Qt.Key.Key_Down), self).activated.connect(lambda: self.nudge_selected(0, 1))
        QShortcut(QKeySequence(Qt.Key.Key_Left), self).activated.connect(lambda: self.nudge_selected(-1, 0))
        QShortcut(QKeySequence(Qt.Key.Key_Right), self).activated.connect(lambda: self.nudge_selected(1, 0))
        QShortcut(QKeySequence("R"), self).activated.connect(self._enter_rotate_for_selected)
        QShortcut(QKeySequence("S"), self).activated.connect(self._enter_scale_for_selected)

    def apply_dark_style(self):
        self.setStyleSheet("""
            QMainWindow { background-color: #0b0f14; }
            QWidget { color: #e5e7eb; font-family: 'Segoe UI'; }
            QListWidget { background-color: #161c22; border: 1px solid #2d3743; outline: 0; }
            QListWidget::item { padding: 4px; border-bottom: 1px solid #1f272e; }
            QListWidget::item:selected { background-color: #0284c7; color: white;}
            QListWidget#FrameView { background-color: #1e1e1e; }
            QListWidget#FrameView::item { border: none; margin: 2px; }
            QListWidget#FrameView::item:selected { background-color: rgba(2, 132, 199, 100); border: 1px solid #38bdf8; }
            QPushButton { background-color: #1f2937; border: 1px solid #374151; padding: 6px; border-radius: 4px; }
            QPushButton:hover { background-color: #374151; }
            QPushButton#ActionBtn { background-color: #059669; font-weight: bold; }
            QPushButton#ActionBtn:hover { background-color: #047857; }
            QSpinBox, QDoubleSpinBox, QLineEdit { background-color: #1a222c; border: 1px solid #374151; padding: 4px; color: white;}
            QCheckBox { color: #e5e7eb; spacing: 4px; }
            QCheckBox::indicator { width: 14px; height: 14px; border: 1px solid #374151; background: #1a222c; border-radius: 3px; }
            QCheckBox::indicator:checked { background: #059669; border-color: #059669; }
        """)

    def init_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(5, 5, 5, 5)

        main_splitter = QSplitter(Qt.Orientation.Vertical)
        
        # --- 上半部分 (资源浏览) ---
        top_widget = QWidget()
        top_layout = QVBoxLayout(top_widget)
        top_layout.setContentsMargins(0, 0, 0, 0)
        res_splitter = QSplitter(Qt.Orientation.Horizontal)
        
        col1 = QWidget(); l1 = QVBoxLayout(col1); l1.setContentsMargins(0,0,0,0)
        npk_btn_row = QHBoxLayout()
        btn_load = QPushButton("📁 加载 NPK...")
        btn_load.clicked.connect(self.load_npk_action)
        btn_remove_npk = QPushButton("🗑")
        btn_remove_npk.setFixedWidth(32)
        btn_remove_npk.setToolTip("移除选中 NPK")
        btn_remove_npk.clicked.connect(self.remove_selected_npk)
        npk_btn_row.addWidget(btn_load)
        npk_btn_row.addWidget(btn_remove_npk)
        self.list_npk = QListWidget()
        self.list_npk.itemSelectionChanged.connect(self.on_npk_selected)
        l1.addLayout(npk_btn_row); l1.addWidget(self.list_npk)
        
        col2 = QWidget(); l2 = QVBoxLayout(col2); l2.setContentsMargins(0,0,0,0)
        self.list_img = QListWidget()
        self.list_img.itemSelectionChanged.connect(self.on_img_selected)
        l2.addWidget(QLabel("📦 内部 IMG 组")); l2.addWidget(self.list_img)
        
        col3 = QWidget(); l3 = QVBoxLayout(col3); l3.setContentsMargins(0,0,0,0)
        gallery_header = QHBoxLayout()
        gallery_header.addWidget(QLabel("🖼️ 帧预览 (双击进入画布。按 Ctrl+D 复制)"))
        self.lbl_loading = QLabel(""); self.lbl_loading.setStyleSheet("color: #fbbf24;")
        gallery_header.addWidget(self.lbl_loading); gallery_header.addStretch()
        
        self.list_frames = QListWidget()
        self.list_frames.setObjectName("FrameView")
        self.list_frames.setViewMode(QListWidget.ViewMode.IconMode) 
        self.list_frames.setIconSize(QSize(80, 80)) 
        self.list_frames.setResizeMode(QListWidget.ResizeMode.Adjust) 
        self.list_frames.setSpacing(5)
        self.list_frames.itemDoubleClicked.connect(self.on_frame_double_clicked)
        l3.addLayout(gallery_header); l3.addWidget(self.list_frames)
        
        res_splitter.addWidget(col1); res_splitter.addWidget(col2); res_splitter.addWidget(col3)
        res_splitter.setSizes([200, 250, 750]) 
        top_layout.addWidget(res_splitter)
        
        # --- 下半部分 (画布与控制) ---
        bottom_widget = QWidget()
        bottom_layout = QHBoxLayout(bottom_widget)
        bottom_layout.setContentsMargins(0,0,0,0)
        bottom_splitter = QSplitter(Qt.Orientation.Horizontal)
        
        self.canvas_view = UICanvasView()
        self.canvas_view.selection_updated.connect(self.update_inspector)
        
        right_panel = QWidget()
        right_panel.setMinimumWidth(300)
        right_panel_outer_layout = QVBoxLayout(right_panel)
        right_panel_outer_layout.setContentsMargins(0, 0, 0, 0)
        right_panel_outer_layout.setSpacing(0)

        # 用 QScrollArea 包裹右侧内容，防止内容变化挤压分割器
        right_scroll = QScrollArea()
        right_scroll.setWidgetResizable(True)
        right_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        right_scroll.setStyleSheet("""
            QScrollArea { border: none; background: #161d27; }
            QScrollBar:vertical { background: #1a2233; width: 8px; border-radius: 4px; }
            QScrollBar::handle:vertical { background: #3a4a5c; border-radius: 4px; min-height: 20px; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
        """)
        right_inner = QWidget()
        right_inner.setStyleSheet("background: #161d27;")
        right_layout = QVBoxLayout(right_inner)
        right_scroll.setWidget(right_inner)
        right_panel_outer_layout.addWidget(right_scroll)

        # 【画布大小设置】
        right_layout.addWidget(QLabel("<b>🖼 画布大小</b>"))
        canvas_size_row = QHBoxLayout()
        self.spin_canvas_w = QSpinBox(); self.spin_canvas_w.setRange(1, 9999); self.spin_canvas_w.setValue(1920)
        self.spin_canvas_h = QSpinBox(); self.spin_canvas_h.setRange(1, 9999); self.spin_canvas_h.setValue(1080)
        btn_apply_canvas = QPushButton("应用")
        btn_apply_canvas.setFixedWidth(46)
        btn_apply_canvas.clicked.connect(self._on_apply_canvas_size)
        canvas_size_row.addWidget(QLabel("W:"))
        canvas_size_row.addWidget(self.spin_canvas_w)
        canvas_size_row.addWidget(QLabel("H:"))
        canvas_size_row.addWidget(self.spin_canvas_h)
        canvas_size_row.addWidget(btn_apply_canvas)
        right_layout.addLayout(canvas_size_row)

        # 【背景设置】
        right_layout.addWidget(QLabel("<b>🎨 背景设置</b>"))
        bg_form = QFormLayout()
        self.btn_frame_preview_bg = QPushButton("选择颜色")
        self.btn_workspace_bg = QPushButton("选择颜色")
        self.btn_canvas_bg = QPushButton("选择颜色")
        for btn in (self.btn_frame_preview_bg, self.btn_workspace_bg, self.btn_canvas_bg):
            btn.setMinimumHeight(28)
        self.btn_frame_preview_bg.clicked.connect(lambda: self.choose_background_color("frame_preview"))
        self.btn_workspace_bg.clicked.connect(lambda: self.choose_background_color("workspace"))
        self.btn_canvas_bg.clicked.connect(lambda: self.choose_background_color("canvas"))
        bg_form.addRow("帧预览:", self.btn_frame_preview_bg)
        bg_form.addRow("工作区:", self.btn_workspace_bg)
        bg_form.addRow("画布:", self.btn_canvas_bg)
        right_layout.addLayout(bg_form)
        right_layout.addSpacing(4)

        # 【画面缩放】
        zoom_row = QHBoxLayout()

        btn_fit = QPushButton("适应窗口")
        btn_fit.clicked.connect(self.canvas_view.fit_in_view_canvas)
        btn_zoom_reset = QPushButton("100%")
        btn_zoom_reset.clicked.connect(self.canvas_view.reset_zoom)
        zoom_row.addWidget(btn_fit)
        zoom_row.addWidget(btn_zoom_reset)
        right_layout.addLayout(zoom_row)
        right_layout.addSpacing(4)

        # 【图层面板】
        layer_header = QHBoxLayout()
        layer_header.addWidget(QLabel("<b>🗂 图层面板</b>"))
        layer_header.addStretch()
        right_layout.addLayout(layer_header)
        self.layer_panel = LayerPanel(self.canvas_view)
        right_layout.addWidget(self.layer_panel)
        
        # 【功能区】：添加工具
        tools_layout = QHBoxLayout()
        btn_add_text = QPushButton("🅰️ 添加文字")
        btn_add_text.setObjectName("ActionBtn")
        btn_add_text.clicked.connect(self.add_text_to_canvas)
        btn_import_img = QPushButton("🖼️ 导入图片")
        btn_import_img.setObjectName("ActionBtn")
        btn_import_img.clicked.connect(self.import_image_to_canvas)
        self.btn_snap = QPushButton("🧲 吸附:ON")
        self.btn_snap.setCheckable(True)
        self.btn_snap.setChecked(True)
        self.btn_snap.setObjectName("ActionBtn")
        # 使用 toggled 信号（而非 clicked），确保按钮点击和快捷键触发时状态一致
        self.btn_snap.toggled.connect(self._on_snap_toggled)
        tools_layout.addWidget(QLabel("<b>🛠️ 快捷工具</b>"))
        tools_layout.addStretch()
        tools_layout.addWidget(self.btn_snap)
        tools_layout.addWidget(btn_add_text)
        tools_layout.addWidget(btn_import_img)
        right_layout.addLayout(tools_layout)
        
        # 【功能区】：对齐与分布
        right_layout.addWidget(QLabel("<b>📏 对齐与分布 (选中多个)</b>"))
        align_grid = QGridLayout()
        btn_align_top = QPushButton("⬆️ 顶对齐"); btn_align_top.clicked.connect(lambda: self.align_selected("top"))
        btn_align_bottom = QPushButton("⬇️ 底对齐"); btn_align_bottom.clicked.connect(lambda: self.align_selected("bottom"))
        btn_align_left = QPushButton("⬅️ 左对齐"); btn_align_left.clicked.connect(lambda: self.align_selected("left"))
        btn_align_right = QPushButton("➡️ 右对齐"); btn_align_right.clicked.connect(lambda: self.align_selected("right"))
        btn_dist_h = QPushButton("↔️ 水平等距"); btn_dist_h.clicked.connect(lambda: self.align_selected("dist_h"))
        btn_dist_v = QPushButton("↕️ 垂直等距"); btn_dist_v.clicked.connect(lambda: self.align_selected("dist_v"))
        align_grid.addWidget(btn_align_top, 0, 0); align_grid.addWidget(btn_align_bottom, 0, 1)
        align_grid.addWidget(btn_align_left, 1, 0); align_grid.addWidget(btn_align_right, 1, 1)
        align_grid.addWidget(btn_dist_h, 2, 0); align_grid.addWidget(btn_dist_v, 2, 1)
        right_layout.addLayout(align_grid)
        right_layout.addSpacing(10)
        
        # 【属性区】：图片专属属性
        self.frame_img_props = QFrame()
        img_form = QFormLayout(self.frame_img_props)
        self.lbl_src = QLabel("-"); self.lbl_src.setWordWrap(True)
        self.lbl_size = QLabel("-")
        img_form.addRow("信息:", self.lbl_src)
        img_form.addRow("尺寸:", self.lbl_size)

        # 图片变换
        transform_row = QHBoxLayout()
        self.btn_flip_h = QPushButton("↔ 水平镜像")
        self.btn_flip_h.clicked.connect(self._on_flip_h)
        self.btn_flip_v = QPushButton("↕ 垂直翻转")
        self.btn_flip_v.clicked.connect(self._on_flip_v)
        transform_row.addWidget(self.btn_flip_h)
        transform_row.addWidget(self.btn_flip_v)
        img_form.addRow("变换:", transform_row)

        self.spin_rotation = QDoubleSpinBox()
        self.spin_rotation.setRange(-360.0, 360.0)
        self.spin_rotation.setSingleStep(1.0)
        self.spin_rotation.setSuffix("°")
        self.spin_rotation.valueChanged.connect(self._on_rotation_changed)
        img_form.addRow("旋转:", self.spin_rotation)

        # 去黑底
        effects_row = QHBoxLayout()
        self.btn_remove_black = QPushButton("去黑底")
        self.btn_remove_black.clicked.connect(self._on_remove_black)
        effects_row.addWidget(self.btn_remove_black)
        img_form.addRow("特效:", effects_row)

        
        # ★ 【属性区】：文字专属属性 ★
        self.frame_text_props = QFrame()
        text_form = QFormLayout(self.frame_text_props)
        self.edit_text = QLineEdit()
        self.spin_font_size = QSpinBox(); self.spin_font_size.setRange(8, 200)
        self.btn_color = QPushButton()
        self.btn_color.setFixedSize(50, 24)
        
        self.edit_text.textChanged.connect(self.apply_text_changes)
        self.spin_font_size.valueChanged.connect(self.apply_text_changes)
        self.btn_color.clicked.connect(self.choose_text_color)
        
        text_form.addRow("内容:", self.edit_text)
        text_form.addRow("字号:", self.spin_font_size)
        text_form.addRow("颜色:", self.btn_color)

        # 【属性区】：通用坐标属性 (不管是文字还是图片都有)
        self.frame_common_props = QFrame()
        common_form = QFormLayout(self.frame_common_props)
        self.spin_x = QSpinBox(); self.spin_x.setRange(-9999, 9999)
        self.spin_y = QSpinBox(); self.spin_y.setRange(-9999, 9999)
        self.spin_z = QSpinBox(); self.spin_z.setRange(0, 9999)
        # 透明度：0~100
        opacity_layout = QHBoxLayout()
        self.spin_opacity = QSpinBox()
        self.spin_opacity.setRange(0, 100)
        self.spin_opacity.setSuffix("%")
        self.slider_opacity = QSlider(Qt.Orientation.Horizontal)
        self.slider_opacity.setRange(0, 100)
        opacity_layout.addWidget(self.spin_opacity)
        opacity_layout.addWidget(self.slider_opacity)
        # 备注名称
        self.edit_remark = QLineEdit()
        self.edit_remark.setPlaceholderText("输入备注名称…")
        self.edit_remark.textChanged.connect(self._on_remark_changed)
        
        self.spin_x.valueChanged.connect(self.apply_common_changes)
        self.spin_y.valueChanged.connect(self.apply_common_changes)
        self.spin_z.valueChanged.connect(self.apply_common_changes)
        self.spin_opacity.valueChanged.connect(self.on_opacity_spin_changed)
        self.slider_opacity.valueChanged.connect(self.on_opacity_slider_changed)
        
        common_form.addRow("坐标 X:", self.spin_x)
        common_form.addRow("坐标 Y:", self.spin_y)
        common_form.addRow("层级 Z:", self.spin_z)
        common_form.addRow("透明度:", opacity_layout)
        common_form.addRow("备注:", self.edit_remark)
        
        right_layout.addWidget(QLabel("<b>🔍 选中图元属性</b>"))
        right_layout.addWidget(self.frame_img_props)
        right_layout.addWidget(self.frame_text_props)
        right_layout.addWidget(self.frame_common_props)
        
        self.btn_del_item = QPushButton("❌ 移除选中 (Del)")
        self.btn_del_item.clicked.connect(self.delete_selected_items)
        right_layout.addWidget(self.btn_del_item)
        right_layout.addStretch()
        
        # -- 工程区 --
        right_layout.addWidget(QLabel("<b>⚙️ 工程管理</b>"))
        btn_save_proj = QPushButton("💾 保存当前布局"); btn_save_proj.clicked.connect(self.save_project)
        btn_load_proj = QPushButton("📂 读取布局"); btn_load_proj.clicked.connect(self.load_project)
        btn_export = QPushButton("📤 导出 PNG"); btn_export.clicked.connect(self.export_image)
        btn_export.setObjectName("ActionBtn")
        btn_clear = QPushButton("🗑️ 清空画布")
        btn_clear.clicked.connect(self._clear_canvas_and_refresh)
        right_layout.addWidget(btn_save_proj); right_layout.addWidget(btn_load_proj)
        right_layout.addWidget(btn_export); right_layout.addWidget(btn_clear)

        bottom_splitter.addWidget(self.canvas_view)
        bottom_splitter.addWidget(right_panel)
        bottom_splitter.setSizes([850, 300])
        bottom_layout.addWidget(bottom_splitter)
        
        main_splitter.addWidget(top_widget)
        main_splitter.addWidget(bottom_widget)
        main_splitter.setSizes([280, 520]) 
        main_layout.addWidget(main_splitter)
        
        self.current_npk_path = ""
        
        # 初始隐藏专属属性面板
        self.frame_img_props.hide()
        self.frame_text_props.hide()
        # 将 undo_stack 传给 canvas_view，供拖动移动和变换模式记录撤销
        self.canvas_view.undo_stack = self.undo_stack
        self.canvas_view.host_window = self

    # ================= 拖放 NPK 文件 =================
    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            if any(u.toLocalFile().lower().endswith(".npk") for u in event.mimeData().urls()):
                event.acceptProposedAction()
                return
        event.ignore()

    def dropEvent(self, event):
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                path = url.toLocalFile()
                if path.lower().endswith(".npk"):
                    self._load_npk_file(path)
            event.acceptProposedAction()

    # ================= 业务逻辑：资源加载 =================
    def _warn_pydnfex_unavailable(self):
        detail = f"\n\n详细信息：{PYDNFEX_IMPORT_ERROR}" if PYDNFEX_IMPORT_ERROR else ""
        QMessageBox.warning(
            self,
            "缺少 NPK 解析库",
            "未检测到 pydnfex，无法加载 NPK 文件。\n请重新打包或安装包含 pydnfex 的版本。"
            + detail,
        )

    def _load_npk_file(self, path: str):
        """加载单个 NPK 文件（供按钮和拖放复用）"""
        if not HAS_PYDNFEX:
            self._warn_pydnfex_unavailable()
            return
        if path in self.loaded_npks:
            return
        try:
            with open(path, "rb") as f:
                npk_obj = NPK.open(f); npk_obj.load_all()
            self.loaded_npks[path] = npk_obj
            item = QListWidgetItem(os.path.basename(path))
            item.setData(Qt.ItemDataRole.UserRole, path)
            self.list_npk.addItem(item)
        except Exception as e:
            print(f"加载 NPK 失败: {path}, {e}")
            QMessageBox.critical(self, "加载 NPK 失败", f"无法加载 NPK 文件：\n{path}\n\n{e}")

    def load_npk_action(self):
        if not HAS_PYDNFEX:
            self._warn_pydnfex_unavailable()
            return
        paths, _ = QFileDialog.getOpenFileNames(self, "选择 NPK 文件", "", "NPK (*.npk)")
        for path in paths:
            self._load_npk_file(path)

    def remove_selected_npk(self):
        """移除选中的 NPK，联动清空 IMG/帧列表，并自动选中相邻 NPK"""
        selected = self.list_npk.selectedItems()
        if not selected:
            return
        lw_item = selected[0]
        row = self.list_npk.row(lw_item)
        path = lw_item.data(Qt.ItemDataRole.UserRole)
        if path in self.loaded_npks:
            del self.loaded_npks[path]
        self.list_npk.takeItem(row)

        total = self.list_npk.count()
        if total == 0:
            # 列表已空，清空所有关联面板
            self.list_img.clear()
            self.list_frames.clear()
            self.current_frames_data.clear()
            self.current_npk_path = ""
        else:
            # 自动选中相邻行（优先选删除行的前一行，否则选第0行）
            next_row = min(row, total - 1)
            # 先清除选中，再设置新选中；
            # 若目标行已被选中（同一行），直接手动调用 on_npk_selected
            self.list_npk.blockSignals(True)
            self.list_npk.setCurrentRow(next_row)
            self.list_npk.blockSignals(False)
            # 手动触发刷新，避免因选中状态未变化而不触发信号
            self.on_npk_selected()

    def on_npk_selected(self):
        self.list_img.clear(); self.list_frames.clear()
        selected = self.list_npk.selectedItems()
        if not selected: return
        self.current_npk_path = selected[0].data(Qt.ItemDataRole.UserRole)
        npk_obj = self.loaded_npks.get(self.current_npk_path)
        if not npk_obj: return
        for f in npk_obj.files:
            # pydnfex 默认用 cp949（韩文）解码文件名，实际文件名为中文（GBK）
            # 需要 encode 回 cp949 bytes 再用 gbk 解码还原
            if isinstance(f.name, bytes):
                fname = f.name.decode("gbk", errors="replace")
            else:
                try:
                    fname = f.name.encode("cp949").decode("gbk")
                except (UnicodeEncodeError, UnicodeDecodeError):
                    fname = f.name  # fallback 原始字符串
            if fname.lower().endswith(".img"):
                item = QListWidgetItem(fname)
                item.setData(Qt.ItemDataRole.UserRole, f) 
                self.list_img.addItem(item)

    def on_img_selected(self):
        self.list_frames.clear(); self.current_frames_data.clear()
        selected = self.list_img.selectedItems()
        if not selected: return
        img_file_entry = selected[0].data(Qt.ItemDataRole.UserRole)
        if not img_file_entry: return
        
        # ★ 修复 1: 缓存当前的 IMG 名称，防止线程回调时因焦点改变导致 IndexError
        self.current_loading_img_name = selected[0].text()
        
        if self.loader_thread and self.loader_thread.isRunning():
            self.loader_thread.stop(); self.loader_thread.wait()
            
        self.lbl_loading.setText("⏳ 正在后台提取帧，请稍候...")
        self.loader_thread = FrameLoaderThread(img_file_entry.data)
        self.loader_thread.frame_ready.connect(self.on_single_frame_loaded)
        self.loader_thread.loading_finished.connect(lambda: self.lbl_loading.setText(""))
        self.loader_thread.start()

    def on_single_frame_loaded(self, data):
        i = data["index"]; w = data["w"]; h = data["h"]; ox = data["x"]; oy = data["y"]
        pixmap = QPixmap.fromImage(data["qimg"])
        self.current_frames_data.append({
            "index": i, "x": ox, "y": oy, "w": w, "h": h, "pixmap": pixmap,
            # ★ 修复 1: 使用上面缓存的名称，代替实时获取 UI 选中项
            "img_name": getattr(self, "current_loading_img_name", "Unknown")
        })
        item_text = f"[{i}] {w}x{h}\n({ox}, {oy})"
        list_item = QListWidgetItem(QIcon(pixmap), item_text)
        list_item.setData(Qt.ItemDataRole.UserRole, len(self.current_frames_data) - 1)
        self.list_frames.addItem(list_item)

    # ================= 画布操作与属性面板 =================

    def _connect_item(self, item):
        """为新建图元连接信号"""
        item.position_changed.connect(self.update_inspector)
        item.state_changed.connect(self.refresh_layer_panel)

    def commit_item_state_change(self, item, before_state, description="图元变更"):
        """将图元状态变更提交到撤销栈"""
        after_state = _capture_item_state(item)
        if _item_states_equal(before_state, after_state):
            self.update_inspector()
            return False
        self.undo_stack.push(ItemStateCommand(self, item, before_state, after_state, description))
        return True

    def _apply_item_change(self, item, description, mutator):
        """对单个图元执行变更，并自动生成撤销命令"""
        if item is None:
            return False
        before_state = _capture_item_state(item)
        mutator(item)
        return self.commit_item_state_change(item, before_state, description)

    def on_frame_double_clicked(self, item):
        """双击图片添加到画布"""
        data_idx = item.data(Qt.ItemDataRole.UserRole)
        fd = self.current_frames_data[data_idx]
        canvas_item = self.canvas_view.add_ui_part(
            pixmap=fd["pixmap"], npk_path=self.current_npk_path, img_name=fd["img_name"],
            frame_idx=fd["index"], x=fd["x"], y=fd["y"] 
        )
        self._connect_item(canvas_item)
        self.canvas_view.ensureVisible(canvas_item)
        self.undo_stack.push(AddItemCommand(self, canvas_item, "添加图片"))
        self.refresh_layer_panel()

    def add_text_to_canvas(self):
        """点击添加文字按钮"""
        view_rect = self.canvas_view.viewport().rect()
        scene_pos = self.canvas_view.mapToScene(view_rect.center())
        
        text_item = self.canvas_view.add_text_part(
            text="双击修改文字", font_size=20, color=QColor(255, 255, 255), 
            x=scene_pos.x(), y=scene_pos.y()
        )
        self._connect_item(text_item)
        self.canvas_view.scene.clearSelection()
        text_item.setSelected(True)
        self.undo_stack.push(AddItemCommand(self, text_item, "添加文字"))
        self.refresh_layer_panel()

    def update_inspector(self, _=None):
        """核心：根据选中的物体类型，智能切换右侧面板"""
        items = self.canvas_view.scene.selectedItems()
        
        # 先锁住信号防止触发死循环
        self.spin_x.blockSignals(True); self.spin_y.blockSignals(True); self.spin_z.blockSignals(True)
        self.spin_opacity.blockSignals(True); self.slider_opacity.blockSignals(True)
        self.edit_text.blockSignals(True); self.spin_font_size.blockSignals(True)
        self.edit_remark.blockSignals(True)
        self.spin_rotation.blockSignals(True)


        # 1. 啥也没选
        if not items:
            self.frame_img_props.hide()
            self.frame_text_props.hide()
            self.spin_x.setValue(0); self.spin_y.setValue(0); self.spin_z.setValue(0)
            self.spin_opacity.setValue(100); self.slider_opacity.setValue(100)
            self.spin_x.setEnabled(False); self.spin_y.setEnabled(False); self.spin_z.setEnabled(False)
            self.spin_opacity.setEnabled(False); self.slider_opacity.setEnabled(False)
            self.btn_del_item.setEnabled(False)
            self.edit_remark.setText(""); self.edit_remark.setEnabled(False)
            
        # 2. 选中了单个物体
        elif len(items) == 1:
            item = items[0]
            self.spin_x.setEnabled(True); self.spin_y.setEnabled(True); self.spin_z.setEnabled(True)
            self.spin_opacity.setEnabled(True); self.slider_opacity.setEnabled(True)
            self.btn_del_item.setEnabled(True)
            self.edit_remark.setEnabled(True)
            self.spin_x.setValue(int(item.x())); self.spin_y.setValue(int(item.y())); self.spin_z.setValue(int(item.zValue()))
            opacity_val = int(round(item.opacity() * 100))
            self.spin_opacity.setValue(opacity_val); self.slider_opacity.setValue(opacity_val)
            self.edit_remark.setText(getattr(item, "remark", ""))
            
            # --- 分支 A：选中的是图片 ---
            if getattr(item, "item_type", "") == "image":
                self.frame_img_props.show()
                self.frame_text_props.hide()
                if item.local_path:
                    self.lbl_src.setText(f"[本地图片]\n{os.path.basename(item.local_path)}")
                else:
                    self.lbl_src.setText(f"{os.path.basename(item.npk_path)}\n> {item.img_name}\n> Frame {item.frame_idx}")
                self.lbl_size.setText(f"{item.boundingRect().width()} x {item.boundingRect().height()}")
                self.spin_rotation.setValue(item.rotation_deg)

                
            # --- 分支 B：选中的是文字 ---
            elif getattr(item, "item_type", "") == "text":
                self.frame_img_props.hide()
                self.frame_text_props.show()
                self.edit_text.setText(item.toPlainText())
                self.spin_font_size.setValue(item.font().pointSize())
                color_hex = item.defaultTextColor().name()
                self.btn_color.setStyleSheet(f"background-color: {color_hex}; border: 1px solid white;")

        # 3. 选中了多个物体
        else:
            self.frame_img_props.hide()
            self.frame_text_props.hide()
            self.spin_x.setEnabled(False); self.spin_y.setEnabled(False); self.spin_z.setEnabled(False)
            self.spin_opacity.setEnabled(False); self.slider_opacity.setEnabled(False)
            self.btn_del_item.setEnabled(True)
            self.edit_remark.setText(""); self.edit_remark.setEnabled(False)

        self.spin_x.blockSignals(False); self.spin_y.blockSignals(False); self.spin_z.blockSignals(False)
        self.spin_opacity.blockSignals(False); self.slider_opacity.blockSignals(False)
        self.edit_text.blockSignals(False); self.spin_font_size.blockSignals(False)
        self.edit_remark.blockSignals(False)
        self.spin_rotation.blockSignals(False)


    def apply_common_changes(self):
        """应用通用的坐标变化"""
        items = self.canvas_view.scene.selectedItems()
        if len(items) == 1:
            item = items[0]

            def _apply(target):
                target.setPos(self.spin_x.value(), self.spin_y.value())
                target.setZValue(self.spin_z.value())

            self._apply_item_change(item, "调整图元位置", _apply)

    def on_opacity_spin_changed(self, value):
        """透明度数值框变化 → 同步滑条 + 应用"""
        self.slider_opacity.blockSignals(True)
        self.slider_opacity.setValue(value)
        self.slider_opacity.blockSignals(False)
        self._apply_opacity(value)

    def on_opacity_slider_changed(self, value):
        """透明度滑条变化 → 同步数值框 + 应用"""
        self.spin_opacity.blockSignals(True)
        self.spin_opacity.setValue(value)
        self.spin_opacity.blockSignals(False)
        self._apply_opacity(value)

    def _apply_opacity(self, value):
        items = self.canvas_view.scene.selectedItems()
        if len(items) == 1:
            item = items[0]
            self._apply_item_change(item, "调整图元透明度", lambda target: target.setOpacity(value / 100.0))

    def _on_remark_changed(self, text: str):
        """备注名称变化 → 写入图元并刷新图层行"""
        items = self.canvas_view.scene.selectedItems()
        if len(items) == 1:
            item = items[0]
            self._apply_item_change(item, "修改图元备注", lambda target: setattr(target, "remark", text))

    def _on_flip_h(self):
        """水平镜像切换"""
        items = self.canvas_view.scene.selectedItems()
        if len(items) == 1 and getattr(items[0], "item_type", "") == "image":
            item = items[0]

            def _apply(target):
                target.flip_h = not target.flip_h
                target._apply_transform()

            self._apply_item_change(item, "水平镜像图元", _apply)

    def _on_flip_v(self):
        """垂直翻转切换"""
        items = self.canvas_view.scene.selectedItems()
        if len(items) == 1 and getattr(items[0], "item_type", "") == "image":
            item = items[0]

            def _apply(target):
                target.flip_v = not target.flip_v
                target._apply_transform()

            self._apply_item_change(item, "垂直镜像图元", _apply)

    def _on_rotation_changed(self, value: float):
        """旋转角度变化"""
        items = self.canvas_view.scene.selectedItems()
        if len(items) == 1 and getattr(items[0], "item_type", "") == "image":
            item = items[0]

            def _apply(target):
                target.rotation_deg = value
                target._apply_transform()

            self._apply_item_change(item, "调整旋转角度", _apply)

    def _on_remove_black(self):
        """去黑底（一次性操作）"""
        items = self.canvas_view.scene.selectedItems()
        if len(items) == 1 and getattr(items[0], "item_type", "") == "image":
            item = items[0]

            def _apply(target):
                new_pixmap = remove_black_background(target.raw_pixmap)
                target.raw_pixmap = new_pixmap
                target.pixmap_item.setPixmap(new_pixmap)
                target.remove_black_applied = True
                target._apply_transform()


            self._apply_item_change(item, "去黑底", _apply)




    def _update_color_button_style(self, button, color):
        color_name = QColor(color).name()
        button.setText(color_name.upper())
        button.setStyleSheet(
            f"background-color: {color_name}; color: {'#111111' if QColor(color).lightness() > 128 else '#f9fafb'}; border: 1px solid #4b5563; font-weight: bold;"
        )

    def _update_frame_preview_style(self):
        frame_color = self.frame_preview_bg_color.name()
        self.list_frames.setStyleSheet(f"""
            QListWidget#FrameView {{ background-color: {frame_color}; border: 1px solid #2d3743; outline: 0; }}
            QListWidget#FrameView::item {{ border: none; margin: 2px; }}
            QListWidget#FrameView::item:selected {{ background-color: rgba(2, 132, 199, 100); border: 1px solid #38bdf8; }}
        """)

    def _get_global_settings(self):
        return QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope, "DNFAutoPlay", "DNFUIComposer")

    def _load_global_background_settings(self):
        settings = self._get_global_settings()
        defaults = self.get_background_settings()
        return {
            key: settings.value(f"background/{key}", default, type=str)
            for key, default in defaults.items()
        }

    def _save_global_background_settings(self):
        settings = self._get_global_settings()
        for key, value in self.get_background_settings().items():
            settings.setValue(f"background/{key}", value)
        settings.sync()

    def get_background_settings(self):
        return {
            "frame_preview": self.frame_preview_bg_color.name(),
            "workspace": self.canvas_view.workspace_bg_color.name(),
            "canvas": self.canvas_view.canvas_bg_color.name(),
        }

    def apply_background_settings(self, settings, persist_global=True):
        merged = self.get_background_settings()
        merged.update(settings or {})

        frame_color = QColor(merged["frame_preview"])
        workspace_color = QColor(merged["workspace"])
        canvas_color = QColor(merged["canvas"])
        if not (frame_color.isValid() and workspace_color.isValid() and canvas_color.isValid()):
            return

        self.frame_preview_bg_color = frame_color
        self.canvas_view.set_workspace_background(workspace_color)
        self.canvas_view.set_canvas_background(canvas_color)
        self._update_frame_preview_style()

        if hasattr(self, "btn_frame_preview_bg"):
            self._update_color_button_style(self.btn_frame_preview_bg, frame_color)
        if hasattr(self, "btn_workspace_bg"):
            self._update_color_button_style(self.btn_workspace_bg, workspace_color)
        if hasattr(self, "btn_canvas_bg"):
            self._update_color_button_style(self.btn_canvas_bg, canvas_color)

        if persist_global:
            self._save_global_background_settings()


    def choose_background_color(self, target):
        title_map = {
            "frame_preview": "选择帧预览背景颜色",
            "workspace": "选择工作区背景颜色",
            "canvas": "选择画布背景颜色",
        }
        current = QColor(self.get_background_settings().get(target, "#1e1e1e"))
        picked = QColorDialog.getColor(current, self, title_map.get(target, "选择背景颜色"))
        if picked.isValid():
            self.apply_background_settings({target: picked.name()})

    def _on_apply_canvas_size(self):
        """应用自定义画布大小"""
        self.canvas_view.set_canvas_size(self.spin_canvas_w.value(), self.spin_canvas_h.value())

    def import_image_to_canvas(self):

        """导入本地图片到画布"""
        paths, _ = QFileDialog.getOpenFileNames(
            self, "选择图片", "",
            "图片文件 (*.png *.jpg *.jpeg *.bmp *.gif *.webp *.tiff);;所有文件 (*)"
        )
        if not paths:
            return
        view_rect = self.canvas_view.viewport().rect()
        scene_pos = self.canvas_view.mapToScene(view_rect.center())
        offset = 0
        added_items = []
        for path in paths:
            pixmap = QPixmap(path)
            if pixmap.isNull():
                QMessageBox.warning(self, "导入失败", f"无法加载图片：\n{path}")
                continue
            item = self.canvas_view.add_ui_part(
                pixmap=pixmap,
                npk_path="",
                img_name=os.path.basename(path),
                frame_idx=0,
                x=scene_pos.x() + offset,
                y=scene_pos.y() + offset,
                local_path=path
            )
            self._connect_item(item)
            offset += 15
            added_items.append(item)
        if added_items:
            self.canvas_view.scene.clearSelection()
            added_items[-1].setSelected(True)
            for it in added_items:
                self.undo_stack.push(AddItemCommand(self, it, "导入图片"))
            self.refresh_layer_panel()
            
    def apply_text_changes(self):
        """实时应用文字属性的变化"""
        items = self.canvas_view.scene.selectedItems()
        if len(items) == 1 and getattr(items[0], "item_type", "") == "text":
            item = items[0]

            def _apply(target):
                target.setPlainText(self.edit_text.text())
                font = target.font()
                font.setPointSize(self.spin_font_size.value())
                target.setFont(font)

            self._apply_item_change(item, "修改文字属性", _apply)

    def choose_text_color(self):
        """弹出颜色选择器"""
        items = self.canvas_view.scene.selectedItems()
        if len(items) == 1 and getattr(items[0], "item_type", "") == "text":
            item = items[0]
            current_color = item.defaultTextColor()
            new_color = QColorDialog.getColor(current_color, self, "选择文字颜色")
            if new_color.isValid():
                self._apply_item_change(item, "修改文字颜色", lambda target: target.setDefaultTextColor(new_color))
                self.btn_color.setStyleSheet(f"background-color: {new_color.name()}; border: 1px solid white;")


    # ================= 快捷键与对齐工具 =================
    
    def delete_selected_items(self):
        items = self.canvas_view.scene.selectedItems()
        if not items:
            return
        self.undo_stack.push(RemoveItemsCommand(self, items, "删除图元"))

    def duplicate_selected(self):
        new_items = []
        for item in self.canvas_view.scene.selectedItems():
            new_item = None
            opacity = int(round(item.opacity() * 100))
            if getattr(item, "item_type", "") == "image":
                new_item = self.canvas_view.add_ui_part(
                    pixmap=item.raw_pixmap, npk_path=item.npk_path, img_name=item.img_name,
                    frame_idx=item.frame_idx, x=item.x() + 10, y=item.y() + 10,
                    z_order=item.zValue() + 1, opacity=opacity, local_path=item.local_path,
                    remark=item.remark, flip_h=item.flip_h, flip_v=item.flip_v,
                    rotation_deg=item.rotation_deg,
                    scale_factor=getattr(item, "scale_factor", 1.0),
                    remove_black_applied=getattr(item, "remove_black_applied", False)
                )


            elif getattr(item, "item_type", "") == "text":
                new_item = self.canvas_view.add_text_part(
                    text=item.toPlainText(), font_size=item.font().pointSize(), color=item.defaultTextColor(),
                    x=item.x() + 10, y=item.y() + 10, z_order=item.zValue() + 1, opacity=opacity,
                    remark=item.remark
                )
            
            if new_item:
                self._connect_item(new_item)
                new_items.append(new_item)
                item.setSelected(False) 
        for ni in new_items: ni.setSelected(True)
        if new_items:
            for ni in new_items:
                self.undo_stack.push(AddItemCommand(self, ni, "复制图元"))
            self.refresh_layer_panel()

    def nudge_selected(self, dx, dy):
        items = self.canvas_view.scene.selectedItems()
        if not items:
            return
        moves = [(item, item.pos(), item.pos() + QPointF(dx, dy)) for item in items]
        for item, _, new_pos in moves:
            item.setPos(new_pos)
        self.undo_stack.push(MoveItemsCommand(self, moves, "移动图元"))
        self.update_inspector()

    def align_selected(self, mode):
        items = self.canvas_view.scene.selectedItems()
        if len(items) < 2: return 

        if mode == "top":
            min_y = min(item.y() for item in items)
            for item in items: item.setY(min_y)
        elif mode == "bottom":
            max_bottom = max(item.y() + item.boundingRect().height() for item in items)
            for item in items: item.setY(max_bottom - item.boundingRect().height())
        elif mode == "left":
            min_x = min(item.x() for item in items)
            for item in items: item.setX(min_x)
        elif mode == "right":
            max_right = max(item.x() + item.boundingRect().width() for item in items)
            for item in items: item.setX(max_right - item.boundingRect().width())
        elif mode == "dist_h":
            if len(items) < 3: return
            items.sort(key=lambda item: item.x())
            start_x = items[0].x()
            end_x = items[-1].x()
            total_span = end_x - start_x
            gap = total_span / (len(items) - 1)
            for i in range(1, len(items) - 1):
                items[i].setX(start_x + i * gap)
        elif mode == "dist_v":
            if len(items) < 3: return
            items.sort(key=lambda item: item.y())
            start_y = items[0].y()
            end_y = items[-1].y()
            total_span = end_y - start_y
            gap = total_span / (len(items) - 1)
            for i in range(1, len(items) - 1):
                items[i].setY(start_y + i * gap)
        self.update_inspector()

    # ================= 保存与读取 (升级：支持文字持久化) =================
    
    def save_project(self):
        path, _ = QFileDialog.getSaveFileName(self, "保存布局", "ui_layout.json", "JSON (*.json)")
        if not path: return
        proj = {
            "canvas_size": [self.canvas_view.canvas_w, self.canvas_view.canvas_h],
            "elements": []
        }

        for item in self.canvas_view.scene.items():

            opacity_val = int(round(item.opacity() * 100))
            # 保存图片
            if getattr(item, "item_type", "") == "image":
                el = {
                    "type": "image",
                    "npk_path": item.npk_path, "img_name": item.img_name, "frame_idx": item.frame_idx,
                    "x": int(item.x()), "y": int(item.y()), "z": int(item.zValue()),
                    "opacity": opacity_val,
                    "is_locked": item.is_locked,
                    "is_visible_flag": item.is_visible_flag,
                    "remark": item.remark,
                    "flip_h": item.flip_h,
                    "flip_v": item.flip_v,
                    "rotation_deg": item.rotation_deg,
                    "scale_factor": getattr(item, "scale_factor", 1.0),
                    "remove_black_applied": getattr(item, "remove_black_applied", False),
                }


                if item.local_path:
                    el["local_path"] = item.local_path
                proj["elements"].append(el)
            # 保存文字
            elif getattr(item, "item_type", "") == "text":
                proj["elements"].append({
                    "type": "text",
                    "text": item.toPlainText(),
                    "size": item.font().pointSize(),
                    "color": item.defaultTextColor().name(),
                    "x": int(item.x()), "y": int(item.y()), "z": int(item.zValue()),
                    "opacity": opacity_val,
                    "is_locked": item.is_locked,
                    "is_visible_flag": item.is_visible_flag,
                    "remark": item.remark,
                })
                
        with open(path, "w", encoding="utf-8") as f: json.dump(proj, f, indent=4, ensure_ascii=False)
        QMessageBox.information(self, "成功", "工程已保存！")

    def load_project(self):
        path, _ = QFileDialog.getOpenFileName(self, "读取布局", "", "JSON (*.json)")
        if not path: return
        with open(path, "r", encoding="utf-8") as f: proj = json.load(f)
        self.canvas_view.clear_ui_parts()

        # 恢复画布大小
        canvas_size = proj.get("canvas_size", [1920, 1080])
        self.canvas_view.set_canvas_size(canvas_size[0], canvas_size[1])
        self.spin_canvas_w.setValue(canvas_size[0])
        self.spin_canvas_h.setValue(canvas_size[1])
        
        for el in proj.get("elements", []):


            el_type = el.get("type", "image")
            opacity_val = el.get("opacity", 100)
            is_locked = el.get("is_locked", False)
            is_visible_flag = el.get("is_visible_flag", True)
            remark = el.get("remark", "")
            
            # 还原图片
            if el_type == "image":
                flip_h = el.get("flip_h", False)
                flip_v = el.get("flip_v", False)
                rotation_deg = el.get("rotation_deg", 0.0)
                scale_factor = el.get("scale_factor", 1.0)
                remove_black_applied = el.get("remove_black_applied", False)
                local_path = el.get("local_path", "")


                
                if local_path and os.path.exists(local_path):
                    pixmap = QPixmap(local_path)
                    if not pixmap.isNull():
                        if remove_black_applied:
                            pixmap = remove_black_background(pixmap)
                        c_item = self.canvas_view.add_ui_part(
                            pixmap=pixmap, npk_path="", img_name=os.path.basename(local_path),
                            frame_idx=0, x=el["x"], y=el["y"], z_order=el["z"],
                            opacity=opacity_val, local_path=local_path,
                            is_locked=is_locked, is_visible_flag=is_visible_flag,
                            remark=remark, flip_h=flip_h, flip_v=flip_v,
                            rotation_deg=rotation_deg,
                            scale_factor=scale_factor,
                            remove_black_applied=remove_black_applied
                        )


                        self._connect_item(c_item)
                        continue
                
                npk_path = el["npk_path"]
                if not npk_path:
                    continue

                # IMG名称中文编码容错
                img_name_raw = el["img_name"]
                img_name = img_name_raw if isinstance(img_name_raw, str) else img_name_raw.decode("gbk", errors="replace")

                if npk_path not in self.loaded_npks and os.path.exists(npk_path):
                    try:
                        with open(npk_path, "rb") as f:
                            npk_obj = NPK.open(f); npk_obj.load_all()
                        self.loaded_npks[npk_path] = npk_obj
                        lw_item = QListWidgetItem(os.path.basename(npk_path))
                        lw_item.setData(Qt.ItemDataRole.UserRole, npk_path); self.list_npk.addItem(lw_item)
                    except: continue
                    
                npk_obj = self.loaded_npks.get(npk_path)
                if not npk_obj: continue

                def _fname(f):
                    if isinstance(f.name, bytes):
                        return f.name.decode("gbk", errors="replace")
                    try:
                        return f.name.encode("cp949").decode("gbk")
                    except (UnicodeEncodeError, UnicodeDecodeError):
                        return f.name

                img_file = next((f for f in npk_obj.files if _fname(f) == img_name), None)
                if not img_file: continue
                
                try:
                    img_obj = IMGFactory.open(BytesIO(img_file.data))
                    current_f = img_obj.images[el["frame_idx"]]
                    
                    if isinstance(current_f, ImageLink):
                        t = getattr(current_f, 'target', getattr(current_f, 'link', getattr(current_f, '_image', -1)))
                        if isinstance(t, int) and 0 <= t < len(img_obj.images): 
                            current_f = img_obj.images[t]
                    
                    pil_img = img_obj.build(current_f)
                    if not pil_img: continue
                    if pil_img.mode != "RGBA": pil_img = pil_img.convert("RGBA")
                    
                    w, h = pil_img.size
                    pixmap = QPixmap.fromImage(QImage(pil_img.tobytes("raw", "RGBA"), w, h, QImage.Format.Format_RGBA8888))
                    if remove_black_applied:
                        pixmap = remove_black_background(pixmap)
                    
                    c_item = self.canvas_view.add_ui_part(
                        pixmap=pixmap, npk_path=npk_path, img_name=img_name,
                        frame_idx=el["frame_idx"], x=el["x"], y=el["y"], z_order=el["z"],
                        opacity=opacity_val, is_locked=is_locked, is_visible_flag=is_visible_flag,
                        remark=remark, flip_h=flip_h, flip_v=flip_v,
                        rotation_deg=rotation_deg,
                        scale_factor=scale_factor,
                        remove_black_applied=remove_black_applied
                    )


                    self._connect_item(c_item)
                except Exception as e: 
                    print(f"还原图片时出错: {e}")
            
            # 还原文字
            elif el_type == "text":
                c_item = self.canvas_view.add_text_part(
                    text=el.get("text", "文字"),
                    font_size=el.get("size", 16),
                    color=QColor(el.get("color", "#FFFFFF")),
                    x=el["x"], y=el["y"], z_order=el["z"],
                    opacity=opacity_val, is_locked=is_locked, is_visible_flag=is_visible_flag,
                    remark=remark
                )
                self._connect_item(c_item)
        
        self.refresh_layer_panel()

    # ================= 新增辅助方法 =================

    def refresh_layer_panel(self, changed_item=None):
        """统一刷新图层面板：state_changed 触发时局部刷新行；图元增删时全量重建"""
        if changed_item is not None:
            # 局部刷新：只更新对应行的眼睛/锁按钮显示
            self.layer_panel._refresh_row(changed_item)
        else:
            # 全量重建：图元数量变化时调用
            self.layer_panel.refresh()

    def toggle_snap(self):
        """通过按钮 toggle() 统一走 toggled 信号，保持状态一致"""
        self.btn_snap.toggle()

    def _enter_rotate_for_selected(self):
        """R 键：对选中的单个图片图元进入旋转模式"""
        items = self.canvas_view.scene.selectedItems()
        if len(items) == 1 and getattr(items[0], "item_type", "") == "image":
            self.canvas_view.enter_rotate_mode(items[0])

    def _enter_scale_for_selected(self):
        """S 键：对选中的单个图片图元进入缩放模式"""
        items = self.canvas_view.scene.selectedItems()
        if len(items) == 1 and getattr(items[0], "item_type", "") == "image":
            self.canvas_view.enter_scale_mode(items[0])


    def _on_snap_toggled(self, checked: bool):
        """吸附按钮 toggled 信号处理（按钮点击和 S 键都走这里）"""
        self.canvas_view.snap_enabled = checked
        self.btn_snap.setText(f"🧲 吸附:{'ON' if checked else 'OFF'}")

    def _clear_canvas_and_refresh(self):
        """清空画布并刷新图层面板"""
        self.canvas_view.clear_ui_parts()
        self.refresh_layer_panel()

    def export_image(self):
        """导出画布为 PNG 图片"""
        import math
        from PySide6.QtCore import QRectF
        
        # 弹出导出模式选择
        dlg = QDialog(self)
        dlg.setWindowTitle("导出 PNG")
        dlg.setFixedSize(300, 180)
        dlg.setStyleSheet("QDialog { background: #1e2630; } QLabel, QRadioButton { color: #e5e7eb; }")
        dlg_layout = QVBoxLayout(dlg)
        dlg_layout.addWidget(QLabel("选择导出范围："))
        
        btn_all = QRadioButton("全部内容（场景包围盒）")
        btn_view = QRadioButton("当前视口")
        btn_all.setChecked(True)
        dlg_layout.addWidget(btn_all)
        dlg_layout.addWidget(btn_view)
        
        btn_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btn_box.accepted.connect(dlg.accept)
        btn_box.rejected.connect(dlg.reject)
        dlg_layout.addWidget(btn_box)
        
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        
        save_path, _ = QFileDialog.getSaveFileName(self, "导出 PNG", "output.png", "PNG (*.png)")
        if not save_path:
            return
        
        # 确定导出区域
        if btn_view.isChecked():
            export_rect = self.canvas_view.mapToScene(self.canvas_view.viewport().rect()).boundingRect()
        else:
            visible_items = [i for i in self.canvas_view.scene.items()
                             if isinstance(i, (CanvasItem, CanvasTextItem)) and getattr(i, "is_visible_flag", True)]
            if not visible_items:
                QMessageBox.warning(self, "提示", "画布中没有可见图元，无法导出。")
                return
            export_rect = QRectF()
            for it in visible_items:
                export_rect = export_rect.united(it.mapToScene(it.boundingRect()).boundingRect())
        
        if export_rect.isEmpty():
            QMessageBox.warning(self, "提示", "导出区域为空。")
            return
        
        # 临时隐藏所有辅助线和画布边框
        helper_items = [i for i in self.canvas_view.scene.items()
                        if isinstance(i, (QGraphicsLineItem, QGraphicsRectItem))]
        for hi in helper_items:
            hi.setVisible(False)
        
        try:
            # M-5 修复：使用 ceil 避免边缘像素丢失
            img_w = max(1, math.ceil(export_rect.width()))
            img_h = max(1, math.ceil(export_rect.height()))
            qimage = QImage(img_w, img_h, QImage.Format.Format_ARGB32)
            qimage.fill(Qt.GlobalColor.transparent)
            
            painter = QPainter(qimage)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            self.canvas_view.scene.render(painter, source=export_rect)
            painter.end()
        finally:
            # 恢复辅助线可见性
            for hi in helper_items:
                hi.setVisible(True)
        
        if qimage.save(save_path, "PNG"):
            QMessageBox.information(self, "导出成功", f"已保存到：\n{save_path}")
        else:
            QMessageBox.warning(self, "导出失败", "图片保存失败，请检查路径权限。")


if __name__ == "__main__":
    app = QApplication(sys.argv)
    win = UIComposerWindow()
    win.show()
    sys.exit(app.exec())
