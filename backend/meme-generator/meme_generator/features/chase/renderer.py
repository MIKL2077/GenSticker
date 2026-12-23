"""Approved v3: CPU-only motion of the donor's own facial features."""
from dataclasses import dataclass, replace
import math

import cv2
import numpy as np
from PIL import ImageOps, Image

from .. import face_fusion, expression_math as mesh

@dataclass(frozen=True)
class Slot:
    # Screen-space eye line, output eye spacing and available head room.
    x: float
    y: float
    angle: float
    gap: float
    top: float
    bottom: float
    width: float
    gaze: float

    def grid(self, shape):
        r = math.ceil(max(self.top, self.bottom, self.width) * 1.12)
        x0, y0 = max(0, int(self.x-r)), max(0, int(self.y-r))
        x1, y1 = min(shape[1], int(self.x+r)), min(shape[0], int(self.y+r))
        yy, xx = np.mgrid[y0:y1, x0:x1].astype(np.float32)
        theta = math.radians(self.angle)
        c, s = math.cos(theta), math.sin(theta)
        u = (xx-self.x)*c + (yy-self.y)*s
        v = (yy-self.y)*c - (xx-self.x)*s
        return np.s_[y0:y1, x0:x1], u, v


def coverage(slot, u, v):
    center = (slot.bottom-slot.top)/2
    vertical = (v-center) / ((slot.bottom+slot.top)/2)
    distance = np.sqrt((u/slot.width)**2 + vertical**2)
    t = np.clip((1-distance)/.24, 0, 1)
    return t*t*(3-2*t)


def repair(rgb, slot, regions):
    """Remove old eye surrounds and muzzle before any user images are loaded."""
    roi, u, v = slot.grid(rgb.shape)
    mask = np.zeros(u.shape, np.uint8)
    for cx, cy, rx, ry in regions:
        mask[((u-cx)/rx)**2+((v-cy)/ry)**2 <= 1] = 255
    if (coverage(slot, u, v)[mask > 0] <= 0).any():
        raise ValueError('五官清除区域超出预留脸部范围')
    # Inpaint only a low-resolution copy. All unaffected pixels remain exact.
    h, w = mask.shape
    small = cv2.resize(rgb[roi], (w//4, h//4), interpolation=cv2.INTER_AREA)
    holes = cv2.resize(mask, (w//4, h//4), interpolation=cv2.INTER_NEAREST)
    filled = cv2.inpaint(small, holes, 4, cv2.INPAINT_TELEA)
    patch = cv2.resize(filled, (w, h), interpolation=cv2.INTER_CUBIC)
    base = rgb.copy()
    base[roi][mask > 0] = patch[mask > 0]
    return base


D = 200
ORIGIN = np.float32([280, 200])
SIZE = (560, 560)


@dataclass
class Input:
    rgb: np.ndarray
    points: np.ndarray
    alpha: np.ndarray
    dark: bool
    squash: float


@dataclass(frozen=True)
class Acting:
    look: float         # signed fraction of visible eye width
    aperture: float     # height relative to eye width
    brow: float         # inner brow rise, in canonical pixels
    corners: float      # mouth corner drop relative to half lip width
    purse: float        # lip width multiplier
    pitch: float        # vertical iris offset
    second: float | None = None


def smooth(t):
    t = np.clip(t, 0., 1.)
    return t*t*(3-2*t)


def locate(image):
    if image.width*image.height > 4_000_000:
        raise ValueError('图片过大，请先裁剪或压缩')
    photo = ImageOps.exif_transpose(image).convert('RGBA')
    if not photo.getchannel('A').getbbox():
        raise ValueError('照片全透明')
    photo.thumbnail((512, 512), Image.Resampling.LANCZOS)
    with face_fusion._lock:
        if not face_fusion.warmup():
            raise RuntimeError('缺少项目本地轻量定位器')
        import mediapipe as mp
        pixels = np.asarray(photo.convert('RGB')).copy()
        result = face_fusion._detector.detect(mp.Image(image_format=mp.ImageFormat.SRGB, data=pixels))
    if not result.face_landmarks:
        raise ValueError('未识别到正脸，请换一张照片')
    p = np.float32([(v.x*photo.width, v.y*photo.height) for v in result.face_landmarks[0]])
    a, b = (p[33]+p[133])/2, (p[263]+p[362])/2
    direction = b-a
    length = np.linalg.norm(direction)
    if length < 24 or len(p) < 478:
        raise ValueError('人脸太小，无法稳定控制视线')
    matrix = np.stack([direction, [-direction[1],direction[0]]]) * (D/length**2)
    transform = np.column_stack([matrix, ORIGIN-matrix@((a+b)/2)]).astype(np.float32)
    aligned = cv2.warpAffine(pixels, transform, SIZE, flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REFLECT)
    pts = cv2.transform(p[None], transform)[0]
    lips = (pts[13]+pts[14])/2
    ratio = (lips[1]-ORIGIN[1])/D
    if not .50 < ratio < 1.8:
        raise ValueError('请使用五官无遮挡的正脸')
    alpha = np.zeros(SIZE, np.uint8)
    cv2.fillPoly(alpha, [np.rint(pts[mesh.OVAL]).astype(np.int32)], 255)
    cv2.rectangle(alpha, (41,110), (526,282), 255, -1)
    alpha[max(0, int(pts[152,1]-10)):]=0
    alpha = cv2.warpAffine(np.asarray(photo.getchannel('A')),transform,SIZE) * (alpha/65025.).astype('f')
    distance = cv2.distanceTransform((alpha>.5).astype(np.uint8), cv2.DIST_L2, 3)
    alpha *= smooth(distance/40.)
    dark = all(np.percentile(aligned[180:220,x-35:x+35],85)<75 for x in [180,380])
    if dark:
        yy,xx = np.indices(alpha.shape,dtype=np.float32)
        alpha *= smooth((1.04-np.hypot((xx-274)/213,(yy-249)/282))/.20)
    return Input(aligned, pts, alpha, dark, float(np.clip(ratio/.97,1.,1.15)))


def tension(face, acting):
    """Re-curve the real lip seam and lift inner brows without moving the nose."""
    pts, rgb = face.points, face.rgb
    yy,xx = np.indices(rgb.shape[:2], dtype=np.float32)
    sx,sy = xx.copy(),yy.copy()
    center = (pts[13]+pts[14])/2
    left,right = pts[61], pts[291]
    radius = (right[0]-left[0])/2
    if radius > 20:
        # Remove the photographed smile first, including asymmetry. Keep lip texture.
        width = radius*acting.purse
        t = (xx-center[0])/width
        target = acting.corners*width*(1.08 if face.dark else 1.)
        drop = smooth(np.abs(t)*.89)
        old = np.where(t<0,left[1],right[1])-center[1]
        offset = (target-old)*drop - .24*target
        dy = yy-center[1]-(target*drop-.24*target)
        strength = smooth((2.38-np.abs(t))/1.29) * smooth((radius*1.24-np.abs(dy))/(radius*.96))
        # Protect the nose tip even when the upper lip is close to it.
        guard = pts[1,1] + .10*D
        strength *= smooth((yy-guard)/max(10.,pts[0,1]-guard))
        sx += strength*(xx-center[0])*(1/acting.purse-1)
        sy += strength*(-offset + dy*(.18 if not face.dark else .07))
    if not face.dark:
        for k, sign in [(55,-1),(285,1)]:
            bx,by=pts[k]
            weight = smooth(1.-((xx-bx-sign*14)/82)**2-((yy-by+22)/51)**2)
            sy += acting.brow*.62*weight*smooth((147-yy)/31)
    return cv2.remap(rgb,sx,sy,cv2.INTER_CUBIC,borderMode=cv2.BORDER_REFLECT)


def eyelid(rgb, points, ids, iris, cue):
    """Reshape lids while holding each rim and both eye corners in place."""
    eye = points[ids]
    middle = points[iris]
    cx,cy = (eye[0]+eye[8])/2
    w = float(eye[8,0]-eye[0,0])
    if w < 36 or np.ptp(eye[:,1]) < 8:
        return
    # Confine deformation to each lens interior.
    x0,x1=max(0,int(cx-.69*w)),min(rgb.shape[1],int(cx+.69*w))
    y0,y1=max(0,int(cy-.60*w)),min(rgb.shape[0],int(cy+.72*w))
    region=rgb[y0:y1,x0:x1]
    y,x=np.mgrid[y0:y1,x0:x1].astype('f')
    u=(x-cx)/w
    def curve(index):
        pts=eye[index]
        return np.interp(x,pts[:,0],pts[:,1]).astype('f')
    upper=curve(list(range(9)))
    lower=curve([0,15,14,13,12,11,10,9,8])
    height=np.maximum(1.,lower-upper)
    arch=np.sqrt(np.maximum(0.,1-4*u*u))
    goal=np.maximum(height,.81*cue.aperture*w*arch+.19*height)
    extra=np.minimum(goal-height,.36*w)
    top=upper-extra*.12
    bottom=lower+extra*.88
    # Eyeliner, lashes and corners come from the person. Vertical falloff
    # ends before the upper eyeglass frame and well inside the lower rim.
    yf=np.where(y<top,y+(upper-top)*smooth(1-(top-y)/(.09*w)),
         np.where(y>bottom,y-(bottom-lower)*smooth(1-(y-bottom)/(.45*w)),
                  upper+(y-top)*height/np.maximum(1.,bottom-top)))
    skin=cv2.remap(rgb,x,yf.astype('f'),cv2.INTER_CUBIC,borderMode=cv2.BORDER_REFLECT)
    # Keep an intact, roughly circular iris rather than dragging the whole eye.
    # Sample the wearer's own iris, compress its occluded upper/lower strips.
    ix=cx+cue.look*w
    iy=float(np.median((top+bottom)[np.abs(u)<.07]))/2+cue.pitch*w
    r0=np.linalg.norm(points[iris+1]-points[iris+3])*.5
    radius=np.clip(r0,.205*w,.24*w)
    dx,dy=(x-ix)/radius,(y-iy)/radius
    srcx=middle[0]+dx*r0*.95
    srcy=middle[1]+dy*min(r0*.86, np.max(height)*.46)
    texture=cv2.remap(rgb,srcx.astype('f'),srcy.astype('f'),cv2.INTER_CUBIC,borderMode=cv2.BORDER_REFLECT)
    pupil=smooth((1.03-np.hypot(dx,dy))/.145)
    # Estimate the colour through the person's own lenses, not paper white.
    clear=(y>upper)&(y<lower)&(np.abs(x-middle[0])>r0*.9)&(np.abs(u)<.45)
    value=np.percentile(region[clear],78,axis=0) if clear.any() else np.array([175,155,150])
    white=np.clip(.65*value+.35*np.array([245,239,235]),135,232).astype('f')
    # Soft edges and upper-lid shadow avoid a hard white sticker.
    f=(y-top)/np.maximum(1,bottom-top)
    f=np.clip(f,0.,1.)
    light=1.08-.21*np.minimum(1,4*u*u)-.41*np.exp(-f*4.5)-.21*f**4
    sclera=white*light[...,None]
    inside=smooth((np.minimum(y-top+1.8,bottom-y+1.1))/4.1)*smooth((.5-np.abs(u))/.105)
    eye_rgb=sclera+(texture-sclera)*pupil[...,None]
    blended=skin+(eye_rgb-skin)*inside[...,None]
    # Keep the scanned eye rim, but prevent old iris reflections at its edge.
    band=smooth((y-top+3.)/3.)*smooth((top+3.-y)/2.)*arch
    blended*=1-.29*band[...,None]
    # A central blue specular highlight left above the shifted pupil can read
    # as a second eye. Keep the outline, neutralize just this tiny segment.
    glint=(y>=top-6)&(y<top+1)&(np.abs(x-middle[0])<w*.13)
    blue=glint & (blended[...,2]>blended[...,0]*1.10)
    neutral=np.minimum(blended[...,0]*1.06,blended[...,2])
    blended[blue,2]=neutral[blue]
    region[:]=np.clip(blended,0,255).astype('uint8')


def act(face, cue):
    rgb=tension(face,cue)
    if not face.dark:
        eyelid(rgb,face.points,mesh.L_EYE,468,cue)
        right = cue if cue.second is None else replace(cue,look=cue.second)
        eyelid(rgb,face.points,mesh.R_EYE,473,right)
    return rgb


def fit(base, slot, face, rgb):
    """Operate only on the target pixels. No inference or I/O in this step."""
    roi,u,v = slot.grid(base.shape)
    scale = D/slot.gap
    sx,sy = u*scale+ORIGIN[0], v*(scale*face.squash)+ORIGIN[1]
    warped=cv2.remap(rgb,sx,sy,cv2.INTER_CUBIC,borderMode=cv2.BORDER_REFLECT)
    alpha=cv2.remap(face.alpha,sx,sy,cv2.INTER_LINEAR)*coverage(slot,u,v)
    valid = alpha[::6,::6]>.9
    if valid.sum()<slot.gap**2/36:
        raise ValueError('有效脸部不足')
    bg=base[roi]
    offset=np.clip(bg[::6,::6][valid].mean(0)-warped[::6,::6][valid].mean(0),-55,55)*.25
    warped=cv2.add(warped, tuple(map(float,offset)))
    result=face_fusion.multiband(warped,bg,alpha,levels=4)
    output=base.copy()
    np.copyto(output[roi],result,where=(alpha>.002)[...,None])
    return output


def reflections(face, texture, original, slot, erase):
    if not face.dark:
        raise ValueError('仅用于不透明墨镜')
    result=texture.copy()
    theta=math.radians(slot.angle)
    c,s=math.cos(theta),math.sin(theta)
    scale=1024/1254
    for i, center in enumerate([180,380]):
        # Conservative boundary. Restrict the effect to the actual dark lens.
        cx,cy,rx,ry=erase[i]
        section=np.s_[110:255,center-90:center+90]
        patch=texture[section]
        yy,xx=np.mgrid[110:255,center-90:center+90].astype('f')
        u=(xx-center-4)/79
        v=(yy-181)/53
        r2=u*u+v*v
        shape=smooth((1.-r2)/.44)
        dark=smooth((72.-cv2.cvtColor(patch,cv2.COLOR_RGB2GRAY).astype('f'))/37)
        alpha=cv2.GaussianBlur(dark*shape,(5,5),1.2)
        dx=cx+u*rx*.92
        dy=cy+v*ry*.87
        reflected=cv2.remap(original,(slot.x+scale*(c*dx-s*dy)).astype('f'),
                            (slot.y+scale*(s*dx+c*dy)).astype('f'),cv2.INTER_CUBIC)
        # Keep lens tint. Suppress the warm fur surrounding the eye whites.
        r,g,b=cv2.split(reflected.astype('f'))
        cool=smooth((r-b-18)/50)
        grey=cv2.cvtColor(reflected,cv2.COLOR_RGB2GRAY).astype('f')
        value=np.maximum(0,grey-28)*(.91-.7*cool)
        rgb=value[...,None]*np.float32([.90,.99,1.07])
        result[section]=np.clip(patch+alpha[...,None]*rgb,0,255).astype('uint8')
    return result
