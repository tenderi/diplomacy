/**
 * Inline board map plus a full-viewport zoom/pan viewer.
 *
 * Why this exists (Track I1): the renderer emits 1835x1360 PNGs and `AppLayout` is a
 * `max-w-4xl` (896px) column, so an inline `max-w-full` image is downscaled to ~47% --
 * below the size at which a 32px unit icon or an order arrow is readable. The inline map
 * is therefore a button that opens this viewer, where the same PNG can be inspected at
 * 1:1 and panned.
 *
 * Zoom/pan is hand-rolled rather than pulled from a library: the whole interaction is a
 * single CSS transform, and the repo has no pan/zoom dependency to reuse.
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import { cn } from '@/lib/utils'

/** Zoom bounds. 1 = the image's natural pixel size (1:1). */
const MIN_SCALE = 0.1
const MAX_SCALE = 6
/** Multiplier per zoom-button press / wheel notch. */
const ZOOM_STEP = 1.25

/** Toolbar button: 44x44 minimum tap target on touch, compact from `sm` up. */
const BTN =
  'min-h-11 min-w-11 rounded border border-white/25 px-2 py-1 text-xs leading-none hover:bg-white/15 sm:min-h-8 sm:min-w-8'

type Transform = { scale: number; x: number; y: number }

const IDENTITY: Transform = { scale: 1, x: 0, y: 0 }

function clampScale(scale: number): number {
  return Math.min(MAX_SCALE, Math.max(MIN_SCALE, scale))
}

/**
 * Scale at which the whole image fits a viewport (contain). On a portrait phone the
 * width is the binding side, so this is fit-to-width. A zero-sized viewport (jsdom, or a
 * not-yet-laid-out element) falls back to 1:1 rather than dividing to nothing.
 */
export function fitScaleFor(vw: number, vh: number, nw: number, nh: number): number {
  if (!vw || !vh || !nw || !nh) return 1
  return clampScale(Math.min(vw / nw, vh / nh))
}

/** Phone opening zoom when the viewer knows where the player's units are. */
const FOCUS_SCALE = 0.5

/**
 * Opening transform. Fit unless a phone viewer has `focus` points (image pixels, e.g. the
 * viewing player's units): then ~50% (never below Fit), centred on their centroid and
 * clamped so the view never shows past the image edges. The offset is relative to the
 * image centred in the viewport (the same convention as `Transform`).
 */
export function initialTransformFor(
  vw: number, vh: number, nw: number, nh: number,
  focus: ReadonlyArray<readonly [number, number]> | undefined, phone: boolean,
): Transform {
  const fit = fitScaleFor(vw, vh, nw, nh)
  if (!phone || !focus?.length || !vw || !vh || !nw || !nh) return { scale: fit, x: 0, y: 0 }
  const scale = clampScale(Math.max(fit, FOCUS_SCALE))
  const cx = focus.reduce((a, p) => a + p[0], 0) / focus.length
  const cy = focus.reduce((a, p) => a + p[1], 0) / focus.length
  const limX = Math.max(0, (nw * scale - vw) / 2)
  const limY = Math.max(0, (nh * scale - vh) / 2)
  return {
    scale,
    x: Math.min(limX, Math.max(-limX, -(cx - nw / 2) * scale)),
    y: Math.min(limY, Math.max(-limY, -(cy - nh / 2) * scale)),
  }
}

/**
 * Scale about a fixed point so the pixel under the cursor stays under the cursor.
 * `px`/`py` are relative to the transform's origin (the centre of the viewport).
 */
function zoomAbout(t: Transform, factor: number, px: number, py: number): Transform {
  const scale = clampScale(t.scale * factor)
  // Guard the no-op case so hitting a bound doesn't drift the image.
  if (scale === t.scale) return t
  const ratio = scale / t.scale
  return {
    scale,
    x: px - (px - t.x) * ratio,
    y: py - (py - t.y) * ratio,
  }
}

/** True on a phone-width screen (Tailwind's `sm` breakpoint, 640px): the inline map asks
 * for the phone render there. jsdom has no `matchMedia`, so it reads false in tests. */
export function isPhoneWidth(): boolean {
  return typeof window !== 'undefined' && typeof window.matchMedia === 'function'
    && window.matchMedia('(max-width: 639px)').matches
}

export interface MapViewerProps {
  /** Map PNG URL. */
  src: string
  /** What the full-screen viewer loads, when it should differ from the inline `src`
   * (the inline map may be a phone-width render with larger labels). Defaults to `src`. */
  fullSrc?: string
  /** Describes the map for both the inline image and the dialog (e.g. "Board, S1901M"). */
  alt: string
  /** See `MapLightbox`. */
  focus?: ReadonlyArray<readonly [number, number]>
  className?: string
}

export default function MapViewer({ src, fullSrc, alt, focus, className }: MapViewerProps) {
  const [open, setOpen] = useState(false)

  return (
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        aria-label={`Enlarge map: ${alt}`}
        title="Enlarge map"
        className={cn(
          'group relative block w-full cursor-zoom-in overflow-hidden rounded-md border border-border',
          'focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring',
          className,
        )}
      >
        <img src={src} alt={alt} data-testid="map-inline" className="block h-auto w-full" />
        <span
          aria-hidden="true"
          className={cn(
            'pointer-events-none absolute right-2 top-2 rounded bg-black/70 px-2 py-1',
            // Phone: the map is ~0.2x, so a full-size badge covers a quarter of the
            // northern labels; shrink it there (desktop unchanged).
            'max-sm:right-1 max-sm:top-1 max-sm:px-1.5 max-sm:py-0.5 max-sm:text-[10px] max-sm:leading-4',
            // Visible by default: touch devices have no hover, so only hover-capable
            // pointers get the fade-in behaviour.
            'text-xs font-medium text-white opacity-100 transition-opacity',
            '[@media(hover:hover)]:opacity-0 [@media(hover:hover)]:group-hover:opacity-100',
            '[@media(hover:hover)]:group-focus-visible:opacity-100',
          )}
        >
          Click or tap to enlarge
        </span>
      </button>
      {open && <MapLightbox src={fullSrc ?? src} alt={alt} focus={focus} onClose={() => setOpen(false)} />}
    </>
  )
}

interface MapLightboxProps {
  src: string
  alt: string
  /** Image-pixel points (the viewing player's units) a phone viewer opens centred on. */
  focus?: ReadonlyArray<readonly [number, number]>
  onClose: () => void
}

export function MapLightbox({ src, alt, focus, onClose }: MapLightboxProps) {
  const [transform, setTransform] = useState<Transform>(IDENTITY)
  /** Natural image size, needed to compute the "fit to viewport" scale. */
  const [natural, setNatural] = useState<{ w: number; h: number } | null>(null)
  /** What a resize re-applies: the opening view ('initial', focused on the player's units
   * on a phone), plain Fit after the Fit button ('fit'), or nothing once the user has
   * zoomed or panned (null). */
  const autoMode = useRef<'initial' | 'fit' | null>('initial')
  /** Poll refreshes hand over a new-but-equal `focus` array: key the effect by content. */
  const focusKey = JSON.stringify(focus ?? [])
  const focusRef = useRef(focus)
  focusRef.current = focus
  const dialogRef = useRef<HTMLDivElement>(null)
  const viewportRef = useRef<HTMLDivElement>(null)
  /** Active pointers, for drag-to-pan and two-finger pinch. */
  const pointers = useRef(new Map<number, { x: number; y: number }>())
  /** Pinch baseline: distance between the two pointers on the previous move. */
  const pinchDist = useRef<number | null>(null)
  const [dragging, setDragging] = useState(false)

  /** A user-driven transform change: stops the automatic re-fit on resize. */
  const adjust = useCallback((next: Transform | ((t: Transform) => Transform)) => {
    autoMode.current = null
    setTransform(next)
  }, [])

  const fitScale = useCallback((): number => {
    const vp = viewportRef.current
    if (!natural || !vp) return 1
    return fitScaleFor(vp.clientWidth, vp.clientHeight, natural.w, natural.h)
  }, [natural])

  const fitToViewport = useCallback(() => {
    autoMode.current = 'fit'
    setTransform({ scale: fitScale(), x: 0, y: 0 })
  }, [fitScale])

  // Open fitted, and stay fitted through a resize or rotation until the user zooms or
  // pans. The viewport's size is only known after layout and changes with the window, so
  // the fit is recomputed whenever the image's natural size or the viewport's size
  // changes, not once at load. (Opening at a fixed 55% zoom centred on the *board* is what cropped
  // France and the North Sea on a phone; the phone zoom is centred on the player's own
  // units and clamped to the image instead.)
  useEffect(() => {
    const vp = viewportRef.current
    if (!natural || !vp) return
    const refit = () => {
      if (autoMode.current) {
        setTransform(
          initialTransformFor(
            vp.clientWidth, vp.clientHeight, natural.w, natural.h,
            autoMode.current === 'initial' ? focusRef.current : undefined, isPhoneWidth(),
          ),
        )
      }
    }
    refit()
    window.addEventListener('resize', refit)
    const ro = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(refit)
    ro?.observe(vp)
    return () => {
      window.removeEventListener('resize', refit)
      ro?.disconnect()
    }
  }, [natural, focusKey])

  // Take focus on open and hand it back to whatever had it (the button that opened the
  // lightbox) on close, so a keyboard user isn't dropped at the top of the page.
  useEffect(() => {
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null
    dialogRef.current?.focus()
    return () => {
      if (opener?.isConnected) opener.focus()
    }
  }, [])

  // Suppress background scroll while the overlay owns the viewport.
  useEffect(() => {
    const previous = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    return () => {
      document.body.style.overflow = previous
    }
  }, [])

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation()
        onClose()
      } else if (e.key === '+' || e.key === '=') {
        adjust((t) => zoomAbout(t, ZOOM_STEP, 0, 0))
      } else if (e.key === '-' || e.key === '_') {
        adjust((t) => zoomAbout(t, 1 / ZOOM_STEP, 0, 0))
      } else if (e.key === '0') {
        fitToViewport()
      } else if (e.key === '1') {
        adjust({ scale: 1, x: 0, y: 0 })
      }
    }
    // Capture phase: the map lives inside a page with its own key handling, and Esc
    // here must not also reach whatever is behind the overlay.
    window.addEventListener('keydown', onKeyDown, true)
    return () => window.removeEventListener('keydown', onKeyDown, true)
  }, [onClose, fitToViewport, adjust])

  /** Cursor position relative to the viewport centre, which is the transform origin. */
  const toOrigin = (clientX: number, clientY: number): { px: number; py: number } => {
    const vp = viewportRef.current
    if (!vp) return { px: 0, py: 0 }
    const r = vp.getBoundingClientRect()
    return { px: clientX - (r.left + r.width / 2), py: clientY - (r.top + r.height / 2) }
  }

  const onWheel = (e: React.WheelEvent) => {
    e.preventDefault()
    const { px, py } = toOrigin(e.clientX, e.clientY)
    const factor = e.deltaY < 0 ? ZOOM_STEP : 1 / ZOOM_STEP
    adjust((t) => zoomAbout(t, factor, px, py))
  }

  const onPointerDown = (e: React.PointerEvent) => {
    pointers.current.set(e.pointerId, { x: e.clientX, y: e.clientY })
    e.currentTarget.setPointerCapture?.(e.pointerId)
    if (pointers.current.size === 1) setDragging(true)
  }

  const onPointerMove = (e: React.PointerEvent) => {
    const previous = pointers.current.get(e.pointerId)
    if (!previous) return
    pointers.current.set(e.pointerId, { x: e.clientX, y: e.clientY })

    if (pointers.current.size >= 2) {
      // Pinch: zoom about the midpoint by the change in pointer separation.
      const [a, b] = Array.from(pointers.current.values())
      const dist = Math.hypot(a.x - b.x, a.y - b.y)
      if (pinchDist.current !== null && pinchDist.current > 0) {
        const { px, py } = toOrigin((a.x + b.x) / 2, (a.y + b.y) / 2)
        const factor = dist / pinchDist.current
        adjust((t) => zoomAbout(t, factor, px, py))
      }
      pinchDist.current = dist
      return
    }

    const dx = e.clientX - previous.x
    const dy = e.clientY - previous.y
    adjust((t) => ({ ...t, x: t.x + dx, y: t.y + dy }))
  }

  const endPointer = (e: React.PointerEvent) => {
    pointers.current.delete(e.pointerId)
    if (pointers.current.size < 2) pinchDist.current = null
    if (pointers.current.size === 0) setDragging(false)
  }

  const atNaturalSize = Math.abs(transform.scale - 1) < 0.01
  const zoomPercent = Math.round(transform.scale * 100)

  return (
    <div
      ref={dialogRef}
      role="dialog"
      aria-modal="true"
      aria-label={`Map viewer: ${alt}`}
      tabIndex={-1}
      className="fixed inset-0 z-50 flex flex-col bg-neutral-950 outline-hidden"
    >
      <div className="flex flex-nowrap items-center gap-1.5 border-b border-white/15 bg-neutral-950 px-2 py-2 text-white sm:gap-2 sm:px-3">
        <span className="mr-auto hidden min-w-0 truncate text-sm font-medium sm:block">{alt}</span>
        <span className="mr-auto sm:hidden" />
        <ViewerButton onClick={() => adjust((t) => zoomAbout(t, 1 / ZOOM_STEP, 0, 0))} label="Zoom out">
          &minus;
        </ViewerButton>
        <span className="w-11 text-center text-xs tabular-nums sm:w-14" aria-live="polite">
          {zoomPercent}%
        </span>
        <ViewerButton onClick={() => adjust((t) => zoomAbout(t, ZOOM_STEP, 0, 0))} label="Zoom in">
          +
        </ViewerButton>
        <ViewerButton onClick={fitToViewport} label="Fit map to screen">
          Fit
        </ViewerButton>
        <ViewerButton onClick={() => adjust({ scale: 1, x: 0, y: 0 })} label="Show map at full size">
          1:1
        </ViewerButton>
        <a
          href={src}
          target="_blank"
          rel="noreferrer"
          aria-label="Open PNG"
          title="Open PNG"
          className={cn(BTN, 'flex items-center justify-center text-center')}
        >
          <span aria-hidden="true">&#8599;</span>
          <span className="sr-only">Open PNG</span>
        </a>
        <ViewerButton onClick={onClose} label="Close map viewer">
          &times;
        </ViewerButton>
      </div>

      <div
        ref={viewportRef}
        data-testid="map-viewport"
        onWheel={onWheel}
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={endPointer}
        onPointerCancel={endPointer}
        onDoubleClick={() => (atNaturalSize ? fitToViewport() : adjust({ scale: 1, x: 0, y: 0 }))}
        className={cn(
          'relative flex-1 touch-none overflow-hidden',
          dragging ? 'cursor-grabbing' : 'cursor-grab',
        )}
      >
        <img
          src={src}
          alt={alt}
          draggable={false}
          onLoad={(e) => {
            const img = e.currentTarget
            setNatural({ w: img.naturalWidth || 1, h: img.naturalHeight || 1 })
          }}
          style={{
            transform: `translate(-50%, -50%) translate(${transform.x}px, ${transform.y}px) scale(${transform.scale})`,
          }}
          className="absolute left-1/2 top-1/2 max-w-none origin-center select-none"
        />
      </div>

      <p className="border-t border-white/15 bg-neutral-950 px-3 py-1.5 text-center text-xs text-white/60">
        Drag to pan &middot; pinch to zoom &middot; double-tap for 1:1<span className="hidden sm:inline"> &middot; Esc closes</span>
      </p>
    </div>
  )
}

function ViewerButton({
  onClick,
  label,
  children,
}: {
  onClick: () => void
  label: string
  children: React.ReactNode
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      aria-label={label}
      title={label}
      className={cn(BTN, 'shrink-0')}
    >
      {children}
    </button>
  )
}
