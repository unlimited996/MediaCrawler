import { useCallback, useEffect, useState } from 'react'
import { createPortal } from 'react-dom'
import { ChevronLeft, ChevronRight, X } from 'lucide-react'

/**
 * 图片大图预览（灯箱）。
 *
 * 交互要求：
 *  * 点击缩略图**不���开新标签页**，在当前页面以弹窗显示大图；
 *  * 键盘 ← / → 切换上一张 / 下一张，Esc 关闭；
 *  * 弹窗左右两侧有切换按钮；
 *  * **保持原有图片顺序**：数组顺序即缩略图顺序，不重排；
 *  * **保持当前查看状态**：打开时定位到被点击的那一张，
 *    切换时索引连续推进（末张的下一张回到第一张，首张的上一张回到末张）。
 */
export type ImageLightboxProps = {
  /** 图片地址数组，顺序即展示顺序（S3 优先） */
  images: string[]
  /**
   * 备用地址（通常是原站地址），与 `images` **一一对应**。
   * 展示地址加载失败时自动回落到备用地址。
   */
  fallbackImages?: string[]
  /** 当前查看的索引；null 表示未打开 */
  index: number | null
  /** 关闭弹窗 */
  onClose: () => void
  /** 切换到指定索引（外部也可用于同步状态） */
  onIndexChange: (index: number) => void
}

export function ImageLightbox({ images, fallbackImages, index, onClose, onIndexChange }: ImageLightboxProps) {
  const open = index !== null && index >= 0 && index < images.length
  const total = images.length
  // 已回落到备用地址的索引集合：展示地址（S3）加载失败后改用原站地址，
  // 记录下来避免 onError 反复触发同一张图的回退逻辑。
  const [fellBack, setFellBack] = useState<Record<number, boolean>>({})

  // 切换帖子/图片时清空回退记录
  useEffect(() => {
    setFellBack({})
  }, [images])

  const goPrev = useCallback(() => {
    if (!open || total === 0) return
    onIndexChange((index! - 1 + total) % total)
  }, [index, onIndexChange, open, total])

  const goNext = useCallback(() => {
    if (!open || total === 0) return
    onIndexChange((index! + 1) % total)
  }, [index, onIndexChange, open, total])

  // 键盘：← 上一张 / → 下一张 / Esc 关闭
  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'ArrowLeft') {
        e.preventDefault()
        goPrev()
      } else if (e.key === 'ArrowRight') {
        e.preventDefault()
        goNext()
      } else if (e.key === 'Escape') {
        e.preventDefault()
        onClose()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [goNext, goPrev, onClose, open])

  // 打开时锁定背景滚动
  useEffect(() => {
    if (!open) return
    const prev = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    return () => {
      document.body.style.overflow = prev
    }
  }, [open])

  if (!open) return null
  const primary = images[index!]
  const fallback = (fallbackImages || [])[index!]
  // 已回落到备用地址就用备用地址
  const current = fellBack[index!] && fallback ? fallback : primary

  // 用 Portal 挂到 body：详情面板是**侧栏**（w-[460px]），若祖先有
  // transform/filter/overflow，fixed 定位会相对祖先而非视口 → 灯箱被裁剪。
  return createPortal(
    <div
      className="fixed inset-0 z-[9999] flex items-center justify-center bg-black/85 p-4"
      onClick={onClose}
      role="dialog"
      aria-modal="true"
      aria-label="图片预览"
    >
      {/* 关闭按钮 */}
      <button
        type="button"
        onClick={onClose}
        title="关闭（Esc）"
        className="absolute right-4 top-4 rounded-full border border-cyber-border-subtle bg-cyber-bg-base/80 p-1.5 text-cyber-text-secondary hover:border-cyber-neon-cyan hover:text-cyber-neon-cyan"
      >
        <X className="h-5 w-5" />
      </button>

      {/* 序号：与缩略图顺序一致 */}
      <div className="absolute left-4 top-4 rounded border border-cyber-border-subtle bg-cyber-bg-base/80 px-2 py-1 font-mono text-[11px] text-cyber-text-secondary">
        {index! + 1} / {total}
      </div>

      {/* 左侧上一张 */}
      {total > 1 && (
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation()
            goPrev()
          }}
          title="上一张（←）"
          className="absolute left-4 top-1/2 z-10 -translate-y-1/2 rounded-full border border-cyber-border-subtle bg-cyber-bg-base/80 p-2 text-cyber-text-secondary hover:border-cyber-neon-cyan hover:text-cyber-neon-cyan"
        >
          <ChevronLeft className="h-6 w-6" />
        </button>
      )}

      {/* 右侧下一张 */}
      {total > 1 && (
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation()
            goNext()
          }}
          title="下一张（→）"
          className="absolute right-4 top-1/2 z-10 -translate-y-1/2 rounded-full border border-cyber-border-subtle bg-cyber-bg-base/80 p-2 text-cyber-text-secondary hover:border-cyber-neon-cyan hover:text-cyber-neon-cyan"
        >
          <ChevronRight className="h-6 w-6" />
        </button>
      )}

      {/* 大图本体：点击图片本身不关闭 */}
      <img
        key={`${index!}-${current}`}
        src={current}
        alt={`图片 ${index! + 1}`}
        referrerPolicy="no-referrer"
        onClick={(e) => e.stopPropagation()}
        onError={(e) => {
          // 展示地址（S3）加载失败 → 改用备用地址（原站）。
          // 只回退一次，避免两个地址都失败时反复重设 src 造成循环。
          if (fallback && !fellBack[index!]) {
            setFellBack((prev) => ({ ...prev, [index!]: true }))
          } else {
            e.currentTarget.style.opacity = '0.25'
          }
        }}
        className="max-h-[90vh] max-w-[92vw] rounded border border-cyber-border-subtle object-contain shadow-2xl"
      />
    </div>,
    document.body,
  )
}

export default ImageLightbox
