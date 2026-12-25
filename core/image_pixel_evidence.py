from __future__ import annotations

from pathlib import Path
from typing import Any


PIXEL_EVIDENCE_VERSION = "local-pixels-v29-photo-framing"


def inspect_image_pixel_evidence(path: Path) -> dict[str, Any]:
    from PIL import Image, ImageFilter, ImageStat

    with Image.open(path) as opened:
        image = opened.convert("RGB")
        width, height = image.size
        if width < 20 or height < 20:
            raise ValueError(f"image is too small for pixel evidence: {path} ({width}x{height})")
        border = max(4, min(width, height) // 20)
        import numpy as np
        white=(np.asarray(image)>=240).all(2)
        border_total=2*border*(width+height-2*border)
        white_border_ratio=float(white.sum()-white[border:-border,border:-border].sum())/border_total
        corners = (
            image.getpixel((0, 0)),
            image.getpixel((width - 1, 0)),
            image.getpixel((0, height - 1)),
            image.getpixel((width - 1, height - 1)),
        )
        external_white_ratio = _edge_connected_white_ratio(image)
        sample = image.resize((96, 96)).convert("L")
        contrast = np.asarray(sample).reshape(6, 16, 6, 16).std(axis=(1, 3))
        localized = 2 <= int((contrast >= 7).sum()) <= 14 and contrast.max() >= 16
        has_content = bool(localized or ImageStat.Stat(sample).stddev[0] >= 10)
        # Photographs usually have tonal variation in most of the image.
        # Sparse line art, uniform placeholders and single white-page graphics don't.
        edges = sample.filter(ImageFilter.FIND_EDGES)
        detailed_tiles = sum(
            ImageStat.Stat(tile).stddev[0] >= 12 and ImageStat.Stat(edge_tile).mean[0] >= 4
            for top in range(0, 96, 24) for left in range(0, 96, 24)
            for box in [(left, top, left + 24, top + 24)]
            for tile, edge_tile in [(sample.crop(box), edges.crop(box))]
        )
        regions, capped_rulers, studio_labels, edge_candidates = _diagram_and_label_regions(image) if has_content else ([], [], [], [])
        caption,caption_regions,scale_labels = _caption_evidence(image) if has_content else (False,[],[])
        whole_image_caption = caption and not caption_regions
        demonstrations = _demonstration_regions(image) if has_content else []
        border_sample=np.asarray(image.resize((80,80)))
        edge=np.concatenate((border_sample[0],border_sample[-1],border_sample[:,0],border_sample[:,-1]))
        pale_cutout=bool(min(width,height)/max(width,height)<.65 and all(min(c)>=240 for c in corners)
                         and ((edge.min(axis=1)>=217).mean()>=.9
                              or white_border_ratio>=.16 and external_white_ratio>=.025))
        white_corner_count = sum(1 for pixel in corners if min(pixel) >= 240)
        white_background = pale_cutout or white_border_ratio >= .6 and white_corner_count == 4 and external_white_ratio >= .08
        foreground = border_sample.min(axis=2) < 210
        clipped_cutout = white_background and sum(bool(edge.mean() >= .12) for edge in
            (foreground[0], foreground[-1], foreground[:,0], foreground[:,-1])) >= 3
        if (detailed_tiles>=9 and not white_background and not (capped_rulers or studio_labels)
                and (regions or caption) and not _printed_photo_text(image)):
            # Uncapped furniture edges and texture are not a printed diagram or caption.
            regions,caption_regions,caption,whole_image_caption=[],[],False,False
            if edge_candidates and not demonstrations:
                demonstrations = _inset_demonstrations(image)
                caption_regions.extend(demonstrations)
        caption_regions.extend(region for region in studio_labels if region not in caption_regions)
        sparse=bool(scale_labels and not (white_background or regions or capped_rulers or caption_regions))
        if sparse:regions=scale_labels
        cropped_detail = has_content and (clipped_cutout or not white_background
            and not (regions or caption or demonstrations or studio_labels)
            and (bool(localized) or _cropped_detail_view(image)))
    return {
        "version": PIXEL_EVIDENCE_VERSION,
        "width": width,
        "height": height,
        "aspect_ratio": round(width / height, 8),
        "square_canvas": width == height,
        "white_border_ratio": round(white_border_ratio, 6),
        "white_corner_count": white_corner_count,
        "external_white_ratio": round(external_white_ratio, 6),
        "has_content": has_content,
        "photo_detail": has_content and detailed_tiles >= 9,
        "cropped_detail": cropped_detail,
        "framing": (_photo_framing(image) if has_content and detailed_tiles >= 9 and not
                    (white_background or regions or demonstrations or cropped_detail or studio_labels) else ''),
        "clipped_cutout": clipped_cutout,
        "complete_view_candidate": bool(white_background and has_content and not clipped_cutout
            and not (regions or caption or demonstrations or studio_labels) and (pale_cutout or detailed_tiles >= 9)),
        "white_background": white_background,
        "isolated_product_view": pale_cutout,
        "has_callout_text": bool(regions or caption_regions or caption),
        "dimension_regions": regions,
        "isolated_unit_labels": sparse,
        "demonstration_regions": demonstrations,
        "capped_rulers": capped_rulers,
        "edge_candidates": edge_candidates,
        "caption_layout": bool(caption_regions) or caption,
        "whole_image_caption": whole_image_caption,
        "studio_labels": studio_labels,
        "caption_regions": caption_regions,
    }


def _photo_framing(image):
    """Framing hints only. Do not infer product identity, part count or materials."""
    import numpy as np
    from scipy import ndimage

    gray = ndimage.gaussian_filter(np.asarray(image.convert("L").resize((160, 160)), float), .9)
    dy, dx = np.abs(np.gradient(gray))
    edges = np.maximum(dy, dx) > 13
    # Multiple disconnected outlines surrounded by a quiet margin. A single
    # inset or a pair of products on white is not a flat lay of components.
    if not any(edge.any() for edge in (edges[:4], edges[-4:], edges[:, :4], edges[:, -4:])):
        outlines, _ = ndimage.label(ndimage.binary_dilation(edges), np.ones((3, 3)))
        spans = [max(x.stop-x.start, y.stop-y.start) for y,x in ndimage.find_objects(outlines)]
        if sum(span >= 32 for span in spans) >= 3:
            return 'separate'

    low, high = np.percentile(gray, (5, 95))
    shapes, _ = ndimage.label(gray < low + .3 * (high-low), np.ones((3, 3)))
    area = np.bincount(shapes.ravel())
    crossings = 0
    for label in np.flatnonzero(area[1:] >= gray.size * .03) + 1:
        region = shapes == label
        center = region[40:-40,40:-40].mean()
        if center < .08:
            continue
        sides = [side.mean() for side in (region[:3], region[-3:], region[:,:3], region[:,-3:])]
        if not any(sides) and center > .3 and np.count_nonzero(np.diff(region[:,60:100].mean(1) > .5)) >= 8:
            return 'open_structure'
        if sum(s > .01 for s in sides) >= 3:
            crossings += 1
        if min(sides) > .05 or center > .3 and max(sides) > .04 and area[label] > .20*gray.size:
            return 'close'
    if crossings >= 2:
        return 'close'

    # A central blank divider spanning the photograph separates panels.
    if any(np.any(np.std(data[60:100], axis=1) < 5) for data in (gray, gray.T)):
        return ''
    # Check for a substantial outline inside the image, allowing small gaps
    # and perspective. Only a positive hint when choosing a subject photo.
    def spans(gradient, axis):
        mask = ndimage.maximum_filter1d(gradient, 5, axis=axis) > 9
        lines = mask if axis else mask.T
        score = lines[16:-16].sum(0)
        peaks = np.flatnonzero((ndimage.maximum_filter1d(score, 11)==score) & (score>=44))
        peaks = peaks[np.argsort(-score[peaks])[:12]]
        return lines.cumsum(0), [(i,j) for i in peaks for j in peaks if 5<i<j<154 and j-i>=60]
    x, cols = spans(dx, 1)
    y, rows = spans(dy, 0)
    for left, right in cols:
        for top, bottom in rows:
            if ((left < 60 and right > 100 or top < 60 and bottom > 100) and
                    min(x[bottom,i]-x[top,i] for i in (left,right)) >= .8*(bottom-top) and
                    min(y[right,i]-y[left,i] for i in (top,bottom)) >= .8*(right-left)):
                return 'framed'
    return ''


def _inset_demonstrations(image):
    """A printed rectangular insert with repeated short labels on its content."""
    import numpy as np
    from scipy import ndimage

    view=image.convert('L')
    view.thumbnail((600,600))
    pixels=np.asarray(view,dtype='int16')
    h,w=pixels.shape
    def rules(data):
        stroke=np.abs(data[2:]-data[:-2])>=12
        runs=ndimage.binary_opening(stroke,structure=np.ones((1,round(data.shape[1]*.14)),bool))
        return [(int((y.start+y.stop)//2+1), x.start, x.stop) for y,x in
                ndimage.find_objects(ndimage.label(runs)[0]) if y.stop-y.start <= 5]
    horizontal,vertical=rules(pixels),rules(pixels.T)
    for top,left,right in horizontal:
        if not (.12*w < left < right < .99*w and right-left < .65*w):
            continue
        for bottom,x0,x1 in horizontal:
            if not (.15*h < bottom-top < .68*h and max(abs(x0-left),abs(x1-right)) <= 5):
                continue
            if not all(any(abs(x-edge)<=5 and abs(start-top)<=7 and abs(end-bottom)<=7
                           for x,start,end in vertical) for edge in (left,right)):
                continue
            interior=pixels[top+5:bottom-5,left+5:right-5]
            ink=(interior<110)&(_local_extrema(interior,np.maximum)-interior>35)
            rows=np.flatnonzero(ink.sum(1)>=2)
            bands=[[(l,r-l,b-t) for l,t,r,b,area in _stroke_boxes(ink[band[0]:band[-1]+1])
                    if 6<=b-t<=42 and 3<=r-l<=1.5*(b-t) and 9<=area<=.96*(r-l)*(b-t)]
                   for band in np.split(rows,np.flatnonzero(np.diff(rows)>3)+1)
                   if len(band) and 6<=band[-1]-band[0]<=48]
            for index,band in enumerate(bands):
                if any(sum(any(abs(l-x)<=4 and abs(width-dx)<=3 and abs(height-dy)<=3 for x,dx,dy in other)
                           for l,width,height in band)>=3 for other in bands[index+1:]):
                    return [{'box':[round(v*1000/span) for v,span in zip((left,top,right,bottom),(w,h,w,h))], 'rotation':0}]
    return []


def _cropped_detail_view(image):
    """Several distinct physical surfaces continue out of frame, including a focal one.

    This is a framing cue only. It cannot establish the identity or action of a person.
    """
    import numpy as np
    from scipy import ndimage

    sample = np.asarray(image.resize((96, 96)), dtype=float)
    smooth = ndimage.gaussian_filter(sample, (1, 1, 0))
    dy, dx = (np.abs(np.gradient(smooth, axis=axis)).max(axis=2) for axis in (0, 1))
    surfaces, _ = ndimage.label(ndimage.binary_opening(np.hypot(dx, dy) < 5, iterations=2))
    counts = np.bincount(surfaces.ravel())
    clipped, focal_surfaces, crosses_subject = 0, 0, False
    for label in np.flatnonzero(counts[1:] >= surfaces.size * .05) + 1:
        region = surfaces == label
        edges = sum(edge.mean() > .05 for edge in (region[0], region[-1], region[:, 0], region[:, -1]))
        clipped += int(edges >= 2)
        focal_surfaces += int(edges >= 2 and region[24:72, 24:72].mean() >= .10)
        if edges >= 3 and region[24:72, 24:72].mean() >= .10:
            crosses_subject = True
    return clipped >= 2 and (crosses_subject or focal_surfaces >= 3)


def _diagram_and_label_regions(image):
    """Find glyphs in the ink of a ruled annotation. Return original-image coordinates per mille."""
    import numpy as np
    from scipy import ndimage

    sample = image.convert("RGB")
    sample.thumbnail((768, 768))
    rgb = np.asarray(sample).astype("int16")
    height, width = rgb.shape[:2]
    capped_rulers = _capped_ruler_regions(rgb)
    hints = []
    if not capped_rulers:
        hints, capped_rulers = _white_diagram_regions(rgb)
    edge_candidates = []
    rules = []
    for vertical, data in ((False, rgb), (True, rgb.transpose(1, 0, 2))):
        if min(data.shape[:2]) < 12:
            continue
        above, mid, below = data[:-6], data[3:-3], data[6:]
        contrast = np.minimum(abs(mid-above).max(2), abs(mid-below).max(2))
        stroke = (contrast > 29) & (abs(above-below).max(2) < 42)
        runs = ndimage.binary_opening(stroke, structure=np.ones((1, max(20, data.shape[1]//18)), bool))
        for y, x in ndimage.find_objects(ndimage.label(runs)[0]):
            start, end = x.start, x.stop - 1
            row = (y.start + y.stop - 1)//2 + 3
            line = data[row, start:end+1]
            ink = np.median(line, axis=0).astype("int16")
            if np.quantile(abs(line-ink).max(1), .85) > 34:
                continue
            # An endpoint tick or arrow distinguishes an annotation from a straight shelf or frame.
            def cap(col):
                patch = data[max(row-7, 0):row+8, max(col-3, 0):col+4]
                similar = (abs(patch-ink).max(2) < 48).any(1)
                return similar.sum() >= 5 and similar[:len(similar)//2-1].any() and similar[len(similar)//2+2:].any()
            left_cap, right_cap = cap(start), cap(end)
            if left_cap or right_cap:
                rules.append((vertical, row, start, end, ink))
            if (not capped_rulers and left_cap and right_cap and end-start >= .35*data.shape[1]
                    and 6 <= row < data.shape[0]-6
                    and (np.minimum(data[row-5,start:end],data[row+5,start:end]).min(1)>227).mean()>.9):
                # One free-standing, double-ended ruler is sufficient for a single product span.
                pad = max(8, round(data.shape[0]*.04))
                low,high=max(0,row-pad),min(data.shape[0],row+pad)
                box=(low,start,high,end) if vertical else (start,low,end,high)
                mark={'box':[round(v*1000/n) for v,n in zip(box,(width,height)*2)],'rotation':0}
                # A hard photographic edge can have the same two end ticks as a ruler.
                # Keep it for a text read, but only promote it on an isolated diagram canvas.
                (capped_rulers if (rgb.min(2)>235).mean()>.86 else edge_candidates).append(mark)
    # Group glyphs by ink family on both axes. The lettering and its leader may
    # have different antialiasing or sit on opposite ends of a diagram.
    gray = rgb.mean(2)
    high = ndimage.maximum_filter(gray, size=9)
    low = ndimage.minimum_filter(gray, size=9)
    chroma = rgb.max(2)-rgb.min(2)
    masks = [(chroma < 50) & (gray < 170) & (high-gray > 36) & (high>218),
             (chroma < 40) & (gray > 225) & (gray-low > 55)]
    for channel in range(3):
        other = np.delete(rgb, channel, 2)
        masks.append((rgb[:,:,channel] - other.max(2) > 16) & (chroma > 32) & (high-low > 24))
    regions = []
    for channel_index,mask in enumerate(masks):
        def same_ink(ink):
            if channel_index==0:return ink.max()-ink.min()<28 and ink.max()<90
            if channel_index==1:return ink.min()>230
            channel=channel_index-2
            return ink[channel]-max(np.delete(ink,channel))>10 and ink.max()-ink.min()>26
        matching=[rule for rule in rules if same_ink(rule[-1])]
        if not matching:continue
        labels,num = ndimage.label(mask, structure=np.ones((3,3), bool))
        glyphs = np.zeros_like(mask)
        for i,obj in enumerate(ndimage.find_objects(labels),1):
            ys,xs = obj
            h,w=ys.stop-ys.start,xs.stop-xs.start
            if not (1 <= min(h,w) and 3 <= max(h,w) <= 40 and max(h,w) < 12*min(h,w)):
                continue
            part=labels[obj]==i
            if 3 <= part.sum() <= .95*w*h:
                glyphs[obj] |= part
        for vertical in (False,True):
            elements = glyphs.T if vertical else glyphs
            words,_ = ndimage.label(ndimage.binary_dilation(elements,structure=np.ones((2,16),bool)))
            for ys,xs in ndimage.find_objects(words):
                h,w = ys.stop-ys.start,xs.stop-xs.start
                if not (5 <= h <= 35 and max(13,1.2*h) <= w <= min(290,22*h)):
                    continue
                obj = (xs,ys) if vertical else (ys,xs)
                selected = np.unique(labels[obj][glyphs[obj]])
                if len(selected)<3:
                    continue
                ys2,xs2=obj
                # Printed labels sit on a locally consistent surface. Busy photo
                # texture has aligned specks, but no quiet border around a word.
                y,x,b,r=ys2.start,xs2.start,ys2.stop,xs2.stop
                patch=rgb[max(0,y-3):min(height,b+3),max(0,x-3):min(width,r+3)]
                edge=np.concatenate([patch[0],patch[-1],patch[:,0],patch[:,-1]])
                if np.quantile(abs(edge-np.median(edge,axis=0)).max(1),.72)>25 and (edge.min(1)>236).mean()<.42:
                    continue
                cx,cy=(x+r)//2,(y+b)//2
                nearby=any(abs((cx if direction else cy)-row)<max(54,(end-start)*.24) and
                           start-45 < (cy if direction else cx)<end+45 for direction,row,start,end,_ in matching)
                if not nearby and not ((edge.min(1)>236).mean()>.42 and gray.mean()>186 and matching):
                    continue
                # Pad to retain separated punctuation and the adjoining unit.
                gap=max(4,min(12,h//2))
                along = min(38, max(12, h*2))
                dx,dy = (gap,along) if vertical else (along,gap)
                coords=[max(0,x-dx),max(0,y-dy),min(width,r+dx),min(height,b+dy)]
                box=[round(v*1000/span) for v,span in zip(coords,(width,height,width,height))]
                if all(sum(abs(a-b) for a,b in zip(box,prior["box"]))>43 for prior in regions):
                    regions.append({"box":box,"rotation":90 if vertical else 0})
    # A lone texture cluster in a lifestyle photograph is insufficient evidence of a diagram.
    regions = sorted(regions,key=lambda r:(r["box"][1],r["box"][0])) if len(regions)>=2 else []
    # White panel borders locate possible inscriptions but do not establish a ruler.
    regions.extend(box for box in hints if box not in regions)
    regions.extend(box for box in capped_rulers if box not in regions)
    regions.extend(box for box in edge_candidates if box not in regions)
    return regions, capped_rulers, _studio_label_regions(rgb), edge_candidates


def _studio_label_regions(rgb):
    """Find separate strings of glyphs on a studio background, including angled labels."""
    import numpy as np
    from scipy import ndimage
    from scipy.spatial import cKDTree
    white = rgb.min(axis=2) >= 210
    # Each caption has its own neutral surround, even on an otherwise photographic canvas.
    if not white.any():
        return []
    labels, _ = ndimage.label(rgb.min(2) < 160, structure=np.ones((3,3),bool))
    glyphs = []
    for index, bounds in enumerate(ndimage.find_objects(labels),1):
        y,x = bounds
        h,w = y.stop-y.start,x.stop-x.start
        if not (2 <= min(h,w) and 4 <= max(h,w) <= 32 and max(h,w) < 6*min(h,w)):
            continue
        if not .14 <= (labels[bounds]==index).mean() <= .91:continue
        glyphs.append((x.start,y.start,x.stop,y.stop))
    if len(glyphs)<3:return []
    boxes=np.asarray(glyphs); centers=(boxes[:,:2]+boxes[:,2:])/2; sizes=(boxes[:,2:]-boxes[:,:2]).max(1)
    tree=cKDTree(centers); unseen=set(range(len(boxes))); regions=[]
    while unseen:
        group=[unseen.pop()]
        for i in group:
            for k in tree.query_ball_point(centers[i],1.5*sizes[i]):
                if k in unseen and .5 <= sizes[i]/sizes[k] <= 2:
                    group.append(k);unseen.remove(k)
        if not 3 <= len(group) <= 26:continue
        points=centers[group]; radii=np.linalg.svd(points-points.mean(0),compute_uv=False)
        if radii[0]<2.5*max(1,radii[1]):continue
        x,y=boxes[group,:2].min(axis=0);r,b=boxes[group,2:].max(axis=0)
        pad=round(np.median(sizes[group])*.7)
        ys=slice(max(0,y-pad),min(white.shape[0],b+pad));xs=slice(max(0,x-pad),min(white.shape[1],r+pad))
        border=white[ys,xs]
        if np.concatenate((border[0],border[-1],border[:,0],border[:,-1])).mean()<.85:continue
        regions.append({'box':[round(v*1000/n) for v,n in zip((xs.start,ys.start,xs.stop,ys.stop),(white.shape[1],white.shape[0])*2)],'rotation':0})
    if len(regions) == 1 and white[::6,::6].mean() < .55:
        return []  # A single label on a photographed prop is insufficient.
    return sorted(regions,key=lambda region:region['box'])


def has_edge_scale(regions):
    return any(((x1<=200 or x0>=800) and y1-y0>=500) or ((y1<=200 or y0>=800) and x1-x0>=500)
               for x0,y0,x1,y1 in (r['box'] for r in regions if isinstance(r,dict) and 'box' in r))


def _white_diagram_regions(rgb):
    """Separate OCR regions from margin scales and aligned strokes interrupted by ink."""
    import numpy as np
    from scipy import ndimage
    height, width = rgb.shape[:2]
    if min(height,width) < 40 or (rgb[::8,::8].min(2) > 237).mean() < .48:
        return [], []
    axes=[]; interrupted=[]
    for vertical, data in ((False, rgb), (True, rgb.transpose(1,0,2))):
        above, middle, below = data[:-6], data[3:-3], data[6:]
        quiet = (above.min(2) >= 228) & (below.min(2) >= 228)
        stroke = quiet & ((np.minimum(above,below) - middle).max(2) >= 9)
        length = max(18, data.shape[1] // 5) | 1
        runs = ndimage.maximum_filter1d(ndimage.minimum_filter1d(stroke, length, axis=1, mode='constant'),
                                        length, axis=1, mode='constant')
        spans=[];segments=[]
        for ys,xs in ndimage.find_objects(ndimage.label(runs)[0]):
            if ys.stop - ys.start > 4:
                continue
            y = (ys.start+ys.stop)//2+3
            pad = max(10, round(data.shape[0]*.065))
            lo, hi = max(0,y-pad), min(data.shape[0],y+pad)
            box = [lo,xs.start,hi,xs.stop] if vertical else [xs.start,lo,xs.stop,hi]
            spans.append({'box':[round(v*1000/n) for v,n in zip(box,(width,height,width,height))], 'rotation':0})
            for py,start,end,prior in segments:
                gap=xs.start-end
                if abs(y-py)>2 or not 3<=gap<=max(14,data.shape[1]*.10):
                    continue
                # The interrupted rule must have an inscription extending on both sides of its stroke.
                ink=data[max(0,y-14):y+15,end:xs.start].min(2)<180
                mid=min(y,14)
                if ink[:max(0,mid-2)].sum()>=5 and ink[mid+3:].sum()>=5:
                    interrupted.extend((prior,spans[-1]))
            segments.append((y,xs.start,xs.stop,spans[-1]))
        axes.append(spans)
    regions=axes[0]+axes[1] if all(axes) else interrupted
    return regions, regions if has_edge_scale(regions) else interrupted


def _capped_ruler_regions(rgb):
    """Locate a fine rule joining two isolated contrasting endpoints, even when its ink differs."""
    import numpy as np
    from scipy import ndimage

    height, width = rgb.shape[:2]
    chroma = rgb.max(2) - rgb.min(2)
    caps = []
    for channel in range(3):
        dominant = rgb[:,:,channel] - np.delete(rgb,channel,2).max(2)
        labels, _ = ndimage.label((dominant>=13)&(chroma>=28))
        for index, (ys, xs) in enumerate(ndimage.find_objects(labels), 1):
            h, w = ys.stop - ys.start, xs.stop - xs.start
            if min(h, w) < 3 or max(h, w) > 16 or min(h, w) / max(h, w) < .65:
                continue
            if xs.start < 3 or ys.start < 3 or xs.stop + 3 >= width or ys.stop + 3 >= height:
                continue
            ink = labels[ys, xs] == index
            if ink.mean() < .55:
                continue
            outer = rgb[ys.start-3:ys.stop+3, xs.start-3:xs.stop+3]
            border = np.concatenate([outer[0], outer[-1], outer[:, 0], outer[:, -1]])
            background = np.median(border,axis=0)
            color = np.median(rgb[ys, xs][ink],axis=0)
            if np.quantile(abs(border-background).max(1), .8) < 20 and abs(color-background).max() >= 35:
                caps.append(((xs.start+xs.stop-1)//2,(ys.start+ys.stop-1)//2,color))
    result = []
    for vertical, pixels in ((False, rgb),(True,rgb.transpose(1,0,2))):
        axis_size = pixels.shape[1]
        spans = []
        for left, (x, y, color) in enumerate(caps):
            column, position = (y, x) if vertical else (x, y)
            for nx, ny, neighbor in caps[left+1:]:
                end, other = (ny, nx) if vertical else (nx, ny)
                start, end = sorted((column, end))
                if abs(position-other)>3 or end-start<axis_size*.25 or abs(color-neighbor).max()>32:
                    continue
                line = (position+other)//2
                if line<5 or line+5>=pixels.shape[0]:
                    continue
                above, below = pixels[line-5,start+8:end-8], pixels[line+5,start+8:end-8]
                center = pixels[line-2:line+3,start+8:end-8]
                stroke = np.minimum(abs(center-above).max(2),abs(center-below).max(2)).max(0)
                quiet = abs(above-below).max(1)
                if ((stroke>=6)&(quiet<19)).mean()<.52:
                    continue
                spans.append((line,start,end))
        kept = []
        for line,start,end in sorted(spans,key=lambda span:span[1]-span[2]):
            if any(abs(line-x)<=3 and y<=start+3 and end<=z+3 for x,y,z in kept):
                continue
            kept.append((line,start,end))
            margin = round(pixels.shape[0]*.065)
            low,high = max(0,line-margin),min(pixels.shape[0],line+margin)
            start,end = max(0,start-8),min(axis_size,end+9)
            box = [low,start,high,end] if vertical else [start,low,end,high]
            result.append({'box':[round(value*1000/span) for value,span in zip(box,(width,height,width,height))],'rotation':0})
    return result


def _demonstration_regions(image):
    """Locate aligned, repeated annotation symbols printed on a neutral inset background."""
    import numpy as np
    from scipy import ndimage
    from PIL import Image
    view = image.convert('RGB')
    view.thumbnail((480, 480))
    rgb = np.asarray(view, dtype=np.int16)
    height, width = rgb.shape[:2]
    hsv = np.asarray(view.convert('HSV'))
    neutral = (rgb.min(axis=2) >= 200) & (np.ptp(rgb,axis=2) <= 29)
    ink = (hsv[:,:,1] >= 125) & (hsv[:,:,2] >= 85)
    # A change of hue inside a single object cannot isolate a printed symbol.
    objects,_ = ndimage.label(~neutral,structure=np.ones((3,3),bool))
    sizes=np.bincount(objects.ravel())
    symbols = []
    hue = (hsv[:,:,0].astype(int)+11)//22 % 12
    for tone in np.unique(hue[ink]):
        marks, _ = ndimage.label(ink & (hue==tone),structure=np.ones((3,3),bool))
        for index, obj in enumerate(ndimage.find_objects(marks),1):
            if obj is None:continue
            sy,sx = obj
            h,w=sy.stop-sy.start,sx.stop-sx.start
            if not (max(8,min(width,height)*.038) <= max(w,h) <= min(width,height)*.20 and 3 <= min(w,h) and 1.5 <= max(w,h)/min(w,h) <= 7):
                continue
            mask=marks[obj]==index
            if not .18 <= mask.mean() <= .76:continue
            if sizes[objects[obj][mask][0]]>mask.size:continue
            box=(sx.start,sy.start,sx.stop,sy.stop)
            shape=np.array(Image.fromarray(mask).resize((22,14),resample=Image.Resampling.NEAREST))
            symbols.append((box,tone,shape))
    matched=set()
    for i, (a,tone,shape) in enumerate(symbols):
        x,y,r,b=a;w,h=r-x,b-y
        for other, ink_tone, mask in symbols[:i]:
            u,v,k,l=other
            if (tone!=ink_tone or not .78 <= (k-u)/w <= 1.28 or not .68 <= (l-v)/h <= 1.45
                or not (abs(x-u)<.5*w or abs(y-v)<.55*h)
                or max(abs(x-u),abs(y-v)) < 1.5*max(w,h)):continue
            if (mask & shape).sum() / (mask | shape).sum() >= .46:
                matched.update((a,other))
    # A matched pair of opposite arrows can be printed in neutral ink on a
    # dark or light photograph. Requiring both arrowheads excludes shelf edges.
    gray = np.asarray(view.convert('L'))
    for mask in ((gray >= 115) & (np.ptp(rgb, axis=2) < 24), (gray <= 120) & (np.ptp(rgb, axis=2) < 24)):
        components, _ = ndimage.label(mask)
        arrows = []
        for index, region in enumerate(ndimage.find_objects(components), 1):
            if region is None:
                continue
            y, x = region
            h, w = y.stop-y.start, x.stop-x.start
            if min(h,w) < .025*min(height,width) or max(h,w) > .24*max(height,width) or not 1.35 <= max(h,w)/min(h,w) <= 4:
                continue
            shape = components[region] == index
            if not .35 <= shape.mean() <= .72 or np.std(gray[region][shape]) > 24:
                continue
            silhouette = shape if h>w else shape.T
            bands = [a.mean() for a in np.array_split(silhouette, 6)]
            reversed_tip = bands[-1] < bands[0]
            if reversed_tip:
                bands.reverse()
            if not (bands[0] < .32 and bands[0]+.15 < bands[1] < max(bands[2:4])-.12
                    and max(bands[2:4]) > max(bands[-2:])+.10 and abs(bands[-1]-bands[-2]) < .12):
                continue
            box=(x.start,y.start,x.stop,y.stop)
            for prev, vertical, reverse in arrows:
                if vertical != (h>w) or reverse == reversed_tip:
                    continue
                px,py,pr,pb=prev
                if (abs(w-(pr-px)) <= .12*w and abs(h-(pb-py)) <= .12*h and
                        (abs(x.start-px)<.15*w if vertical else abs(y.start-py)<.15*h)):
                    matched.update((box,prev))
            arrows.append((box,h>w,reversed_tip))
    return sorted([round(1000*v/n) for v,n in zip(box,(width,height,width,height))] for box in matched)


def _caption_evidence(image: Any):
    """Detect aligned, contrasting glyph-sized shapes without decoding them."""
    import numpy as np

    luminance = image.convert("L")
    gray = luminance.copy()
    gray.thumbnail((512, 512))
    if _has_caption_band(np.asarray(gray), margin=False):
        return True,[],[]
    luminance.thumbnail((768, 768))
    pixels = np.asarray(luminance)
    strip_height = max(1, round(pixels.shape[0] * .22))
    if _has_caption_band(pixels[:strip_height],margin=True) or _has_caption_band(pixels[-strip_height:],margin=True):
        return True,[],[]
    fine=image.convert('L');fine.thumbnail((1200,1200))
    a=np.asarray(fine);h,w=a.shape
    crops=[]
    for y0,y1 in ((0,h//3),(h-h//3,h)):
        for x0,x1 in ((0,w//2),(w//2,w)):
            if _has_caption_band(a[y0:y1,x0:x1],margin=True):
                crops.append({'box':[round(x0*1000/w),round(y0*1000/h),round(x1*1000/w),round(y1*1000/h)],'rotation':0})
    if not crops:
        # Repeated flat caption strips under separate product-detail panels.
        for left,right in ((0,w//2),(w//2,w)):
            panel=a[:,left:right].astype('int16')
            median=np.median(panel,axis=1,keepdims=True)
            flat=(np.abs(panel-median)<=7).mean(axis=1,keepdims=True)>.55
            ink=(median-panel>42)&flat
            lines=np.flatnonzero((ink.sum(axis=1)>=5)&(ink.mean(axis=1)<.33))
            bands=[]
            for group in np.split(lines,np.flatnonzero(np.diff(lines)>3)+1):
                if not len(group):continue
                top,bottom=int(group[0]),int(group[-1])+1
                if 5<=bottom-top<=44 and _aligned_glyphs(ink[top:bottom],True):
                    bands.append({'box':[round(left*1000/w),max(0,round((top-5)*1000/h)),
                                         round(right*1000/w),min(1000,round((bottom+5)*1000/h))],'rotation':0})
            if len(bands)>=2:crops.extend(bands)
    scale_labels=[]
    if not crops:
        # Sparse charts have small inscriptions separated by the product outline.
        # A single clock, logo or prop label cannot establish a distributed chart.
        view=image.convert('L');view.thumbnail((1100,1100));pixels=np.asarray(view)
        ink=(pixels<130)&(_local_extrema(pixels,np.maximum)-pixels.astype('int16')>35)
        glyph_regions=0
        for y in np.array_split(np.arange(pixels.shape[0]),2):
            for x in np.array_split(np.arange(pixels.shape[1]),2):
                region=np.s_[y[0]:y[-1]+1,x[0]:x[-1]+1]
                glyph_regions+=bool(_aligned_glyphs(ink[region],True,pixels[region]))
        if glyph_regions>=3:crops.append({'box':[0,0,1000,1000],'rotation':0})
        else:
            scale_labels=_distributed_units(ink)
            if scale_labels:
                light=(pixels>210)&(pixels.astype('int16')-_local_extrema(pixels,np.minimum)>35)
                scale_labels.extend(_distributed_units(light,angle=True))
    return bool(crops),crops,scale_labels


def _distributed_units(ink,*,angle=False):
    # Short inscriptions end in a pair of raised strokes. Require separate
    # locations. Only transcription can establish a value or product ownership.
    from bisect import bisect_left,bisect_right
    h,w=ink.shape
    strokes=sorted((x,y,r,b) for x,y,r,b,area in _stroke_boxes(ink) if 4<=b-y<=54 and 1<=r-x<=1.2*(b-y) and area>=5)
    ticks=[s for s in strokes if s[3]-s[1]<=16 and ((s[2]-s[0])>.8*(s[3]-s[1]))==angle]
    lines=[]
    for x,y,r,b in ticks:
        t=b-y
        if not angle and not any(0<=u-r<=t*.65 and abs(v-y)<=1 and abs(j-b)<=1 for u,v,i,j in ticks[bisect_left(ticks,(r,)):bisect_right(ticks,(r+t,))]):continue
        digits=[p for p in strokes[bisect_left(strokes,(x-8*t,)):bisect_left(strokes,(x,))] if 0<=x-p[2]<=4*t and abs(p[1]-y)<=t*.35 and 2*t<=p[3]-p[1]<=4*t]
        if len(digits)<2 or x-max(p[2] for p in digits)>t:continue
        if angle and (len(digits)<3 or ink[y+2:b-2,x+2:r-2].all()):continue
        start=min(p[0] for p in digits)-8*t
        box=[max(0,round(start*1000/w)),max(0,round((y-2*t)*1000/h)),
             min(1000,round((r+4*t)*1000/w)),min(1000,round((b+6*t)*1000/h))]
        if all(abs(x-i)+abs(y-j)>max(w,h)*.2 for i,j,_ in lines):lines.append((x,y,box))
    return [{'box':box,'rotation':0} for _,_,box in lines] if angle or len(lines)>=2 else []


def _has_caption_band(pixels: Any, *, margin: bool) -> bool:
    from numpy import maximum, minimum

    signed = pixels.astype('int16')
    for grow in (True, False):
        filtered = _local_extrema(_local_extrema(pixels, maximum if grow else minimum),
                                  minimum if grow else maximum)
        contrast = filtered - signed if grow else signed - filtered
        if _aligned_glyphs(contrast >= 20,margin):return True
    # Opaque captions over photos retain aligned glyphs even when a local
    # contrast mask also connects each letter to a different background edge.
    for ink in ((pixels>230) & (signed-_local_extrema(pixels,minimum)>34),
                (pixels<45) & (_local_extrema(pixels,maximum)-signed>34)):
        if _aligned_glyphs(ink,margin):return True
    return False


def _printed_photo_text(image):
    import numpy as np
    gray=image.convert('L')
    longest=max(gray.size)
    for side in (max(1,min(640,round(longest*.64))),min(1000,longest)):
        view=gray.copy();view.thumbnail((side,side))
        pixels=np.asarray(view);signed=pixels.astype('int16')
        light=_local_extrema(pixels,np.maximum)-signed
        dark=signed-_local_extrema(pixels,np.minimum)
        for ink in ((pixels<65)&(light>35),(pixels<130)&(light>35),(pixels>205)&(dark>35)):
            if _aligned_glyphs(ink,True,pixels):return True
    if longest>1000:
        # Fine caption strokes on a photograph can disappear at thumbnail scale.
        view=gray.copy();view.thumbnail((1100,1100))
        pixels=np.asarray(view)
        ink=(pixels>205)&(pixels.astype('int16')-_local_extrema(pixels,np.minimum)>35)
        for y in np.array_split(np.arange(pixels.shape[0]),2):
            for x in np.array_split(np.arange(pixels.shape[1]),2):
                region=np.s_[y[0]:y[-1]+1,x[0]:x[-1]+1]
                if _aligned_glyphs(ink[region],True,pixels[region]):
                    return True
    return False


def _aligned_glyphs(mask,margin,pixels=None):
    import numpy as np
    photo=pixels is not None
    letters = sorted((left, top, right, bottom) for left, top, right, bottom, area in _stroke_boxes(mask)
                     if (6 if photo else 4) <= bottom-top <= (54 if photo else 44)
                     and 2 <= right-left <= (1.6 if photo else 1.8)*(bottom-top)
                     and 7 <= area <= (.90 if photo else .94)*(bottom-top)*(right-left))
    for index, (left, top, right, bottom) in enumerate(letters):
        height, end = bottom - top, right
        near_edge = margin or top < .2 * mask.shape[0] or bottom > .8 * mask.shape[0]
        minimum_letters = 5 if photo else 6 if near_edge else 7
        group=[(left,top,right,bottom)]
        widths = [right - left]
        for next_index in range(index + 1, len(letters)):
            x, y, next_right, next_bottom = letters[next_index]
            if x - end > (1.05 if photo else 1.25) * height:
                break
            if x < max(left + 1, end - 1) or abs(next_bottom - bottom) > (max(1,height*.14) if photo else max(2,round(height*.22))):
                continue
            if not .63 * height <= next_bottom - y <= (1.25 if photo else 1.42) * height:
                continue
            widths.append(next_right - x)
            if photo:group.append((x,y,next_right,next_bottom))
            end = next_right
            if len(widths) >= minimum_letters and max(widths) - min(widths) >= max(2, height * .19):
                if photo:
                    shades=[np.median(pixels[t:b,l:r][mask[t:b,l:r]]) for l,t,r,b in group]
                    if max(shades)-min(shades)>35:continue
                return True
    return False


def _local_extrema(pixels, reduce):
    """Apply a separable nine-pixel filter with replicated borders."""
    from numpy import pad

    for axis in (1, 0):
        view = pixels if axis == 1 else pixels.T
        width = view.shape[1]
        borders = pad(view, ((0, 0), (4, 4)), mode='edge')
        result = borders[:, :width].copy()
        for offset in range(1, 9):
            reduce(result, borders[:, offset:offset+width], out=result)
        pixels = result if axis == 1 else result.T
    return pixels


def _stroke_boxes(mask: Any) -> list[list[int]]:
    from numpy import diff, pad, unique, where

    edges = diff(pad(mask.astype("int8"), ((0, 0), (1, 1))), axis=1)
    rows, starts = where(edges == 1)
    _, ends = where(edges == -1)
    if len(starts) > 22000:
        return []  # Dense photo texture supplies no reliable glyph segmentation.

    parents: list[int] = []
    bounds: list[list[int]] = []

    def root(index):
        while index != parents[index]:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    previous, previous_y, offset = [], -2, 0
    for row, count in zip(*unique(rows, return_counts=True)):
        y = int(row)
        if y != previous_y + 1:
            previous = []
        current, first = [], 0
        for left, right in zip(starts[offset:offset+count].tolist(), ends[offset:offset+count].tolist()):
            index = len(parents)
            parents.append(index)
            bounds.append([left, y, right, y + 1, right - left])
            while first < len(previous) and previous[first][1] < left:
                first += 1
            for pos in range(first, len(previous)):
                start, _, earlier = previous[pos]
                if start > right:
                    break
                a, b = root(earlier), root(index)
                if a != b:
                    parents[b] = a
                    ax, ay, bx, by, total = bounds[a]
                    x, top, end, bottom, area = bounds[b]
                    bounds[a] = [min(ax, x), min(ay, top), max(bx, end), max(by, bottom), total + area]
            current.append((left, right, index))
        previous, previous_y = current, y
        offset += count
    return [box for index, box in enumerate(bounds) if parents[index] == index]


def _edge_connected_white_ratio(image: Any) -> float:
    sample = image.copy()
    sample.thumbnail((256, 256))
    import numpy as np
    from scipy.ndimage import binary_propagation
    white=(np.asarray(sample)>=240).all(2)
    seed=white.copy()
    seed[1:-1,1:-1]=False
    return float(binary_propagation(seed,mask=white).mean())
