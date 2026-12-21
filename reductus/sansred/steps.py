"""
SANS reduction steps
====================

Set of reduction steps for SANS reduction.
"""

import re
from copy import copy, deepcopy
from io import BytesIO
from collections import OrderedDict

from reductus.dataflow.automod import cache, nocache, module
from reductus.dataflow.calc import process_template
from reductus.dataflow.core import Template

from .sans_helper_functions import *
from .sansdata import RawSANSData, SansData, Sans1dData, SansIQData, Parameters

ALL_ACTIONS = []
IGNORE_CORNER_PIXELS = True



#################
# Loader stuff
#################

def _is_hdf5(fid):
    """Return True if the file object holds an HDF5 (NeXus) file, or a zipped one."""
    head = fid.read(8)
    fid.seek(0)
    return head.startswith(b"\x89HDF") or head.startswith(b"PK")

def _is_calibration_hdf5(fid, name, label, markers):
    """
    Return True if the file object is a NeXus (HDF5) calibration file of one kind.

    NeXus DIV and MASK files have no distinguishing extension, so check for
    ``label`` in the file name, then for any of ``markers`` in the descriptive
    text stored in the file (e.g. "Sensitivity (DIV) created ...").
    """
    if not _is_hdf5(fid):
        return False
    if label in basename(name).upper():
        return True
    from reductus.dataflow.lib.h5_open import h5_open_zip
    try:
        f = h5_open_zip(name, fid)
    except Exception:
        return False
    try:
        for entry in f.values():
            for key in ("title", "experiment_description", "sample/description", "sample/name"):
                field = entry.get(key, None)
                if field is None:
                    continue
                text = field[()]
                if isinstance(text, bytes):
                    text = text.decode("utf-8", "replace")
                if any(marker in str(text) for marker in markers):
                    return True
        return False
    except Exception:
        return False
    finally:
        f.close()
        fid.seek(0)


@cache
@module
def LoadDIV(filelist=None, variance=0.0001):
    """
    loads a DIV file (VAX or NeXuS format) into a SansData obj and returns that.

    **Inputs**

    filelist (fileinfo[]): Files to open.

    variance (float): Target variance of DIV measurement (default 0.0001, i.e. 1% error)
    
    **Returns**

    output (sans2d[]): all the entries loaded.

    2018-04-21 Brian Maranville
    """
    from reductus.dataflow.fetch import url_get
    from .sans_vaxformat import readNCNRSensitivity
    from .loader import _read_nexus_sensitivity

    output = []
    if filelist is None:
        return output
    for fileinfo in filelist:
        path, mtime, entries = fileinfo['path'], fileinfo.get('mtime', None), fileinfo.get('entries', None)
        name = basename(path)
        fid = BytesIO(url_get(fileinfo, mtime_check=False))
        if is_hdf5(fid):
            sens_raw = _read_nexus_sensitivity(name, fid)
        else:
            sens_raw = readNCNRSensitivity(fid)
        data = Uncertainty(sens_raw, sens_raw * variance)
        metadata = OrderedDict([
            ("run.filename", name),
            ("analysis.groupid", -1),
            ("analysis.intent", "DIV"),
            ("analysis.filepurpose", "Sensitivity"),
            ("run.experimentScanID", name),
            ("sample.description", "PLEX"),
            ("sample.name", name),
            ("entry", "entry"),
            ("sample.labl", "PLEX"),
            ("run.configuration", "DIV"),
        ])
        sens = SansData(data=data, metadata=metadata)
        output.append(sens)
    return output


@cache
@module
def LoadRawSANS(filelist=None, check_timestamps=True):
    """
    loads a data file into a RawSansData obj and returns that.

    **Inputs**

    filelist (fileinfo[]): Files to open.
    
    check_timestamps (bool): verify that timestamps on file match request

    **Returns**

    output (raw[]): all the entries loaded.

    2018-04-23 Brian Maranville
    """
    from reductus.dataflow.fetch import url_get
    from .loader import readSANSNexuz
    if filelist is None:
        filelist = []
    data = []
    for fileinfo in filelist:
        path, mtime, entries = fileinfo['path'], fileinfo.get('mtime', None), fileinfo.get('entries', None)
        name = basename(path)
        fid = BytesIO(url_get(fileinfo, mtime_check=check_timestamps))
        if name.upper().endswith(".DIV") or is_div_hdf5(fid, name):
            fid.seek(0)
            entries = [
                RawSANSData(metadata=sens.metadata,
                            detectors={"detector": {"data": {"value": sens.data}}})
                for sens in LoadDIV([fileinfo])
            ]
        elif is_mask_file(fid, name):
            fid.seek(0)
            entries = [
                RawSANSData(metadata=mask.metadata,
                            detectors={"detector": {"data": {"value": mask.data}}})
                for mask in load_masks([fileinfo])
            ]
        else:
            entries = readSANSNexuz(name, fid)
        
        data.extend(entries)

    return data

@cache
@module
def patch(data, patches=None):
    """
    loads a data file into a VSansData obj and returns that.

    **Inputs**

    data (raw[]): datafiles with metadata to patch

    patches (patch_metadata[]:run.filename): patches to be applied, with run.filename used as unique key

    **Returns**

    patched (raw[]): datafiles with patched metadata

    2019-07-26 Brian Maranville
    """
    if patches is None:
        return data
    
    from jsonpatch import JsonPatch
        # make a master dict of metadata from provided key:

    key="run.filename"

    master = OrderedDict([(d.metadata[key], d.metadata) for d in data])
    to_apply = JsonPatch(patches)
    to_apply.apply(master, in_place=True)

    return data

@cache
@module
def autosort(rawdata, subsort="sample.labl", add_scattering=True, trans_sort="run.configuration"):
    """
    redirects a batch of files to different outputs based on metadata in the files

    **Inputs**

    rawdata (sans2d[]): datafiles with metadata to allow sorting

    subsort (str): key on which to order subitems within output lists

    add_scattering {Add sample scatterings together} (bool): Add sample scatterings, within
    group defined by subsort key

    trans_sort (str): key on which to bundle open beam transmission files within output lists

    **Returns**

    sample_scatt (sans2d[]): Sample Scattering

    blocked_beam (sans2d[]): Blocked Beam

    empty_scatt (sans2d[]): Empty Cell Scattering

    sample_trans (sans2d[]): Sample Transmission

    empty_trans (sans2d[]): Empty Cell Transmission

    open_beam_absolute (sans2d[]): Open Beam Transmission used for absolute scaling calculations

    open_beam_trans (sans2d[]): Open Beam Transmission used for transmission calculations

    2019-07-24 Brian Maranville
    2026-01-30 Jeff Krzywon
    """

    sample_scatt = []
    blocked_beam = []
    empty_scatt = []
    sample_trans = []
    empty_trans = []
    open_trans = []
    open_beam_trans = []
    open_beam_absolute = []

    for r in rawdata:
        purpose = r.metadata['analysis.filepurpose'].lower().strip()
        intent = r.metadata['analysis.intent'].lower().strip()
        description = r.metadata['sample.labl'].lower().strip()
        if intent.startswith('blo') or (purpose == 'scattering' and 'block' in description):
            blocked_beam.append(r)
        elif intent.startswith('open') or (purpose == 'transmission' and 'open' in description):
            open_trans.append(r)
        elif purpose == 'scattering' and (intent.startswith('empty') or 'empty' in description):
            empty_scatt.append(r)
        elif purpose == 'transmission' and (intent.startswith('empty') or 'empty' in description):
            empty_trans.append(r)
        elif purpose == 'scattering' and intent == 'sample':
            sample_scatt.append(r)
        elif purpose == 'transmission' and intent == 'sample':
            sample_trans.append(r)

    def keyFunc(l):
        return l.metadata.get(subsort, 0)

    for output in [sample_scatt, blocked_beam, empty_scatt, sample_trans, empty_trans]:
        output.sort(key=keyFunc)
    
    if add_scattering:
        added_samples = OrderedDict()
        for s in sample_scatt:
            key = keyFunc(s)
            added_samples.setdefault(key, [])
            added_samples[key].append(s)
        for key in added_samples:
            added_samples[key] = addSimple(added_samples[key])
        sample_scatt = list(added_samples.values())

    scatt_configs = set([
        sample_i.metadata.get(trans_sort, '').replace('Scatt', '').replace('Trans', '').strip()
        for sample_i in sample_scatt])
    trans_configs = set([
        sample_i.metadata.get(trans_sort, '').replace('Scatt', '').replace('Trans', '').strip()
        for sample_i in sample_trans])
    for open in open_trans:
        sort_val = open.metadata.get(trans_sort, '').replace('Scatt', '').replace('Trans', '').strip()
        if sort_val in scatt_configs:
            open_beam_absolute.append(open)
        if sort_val in trans_configs:
            open_beam_trans.append(open)

    return sample_scatt, blocked_beam, empty_scatt, sample_trans, empty_trans, open_beam_absolute, open_beam_trans


@cache
@module
def LoadSANS(filelist=None, flip=False, transpose=False, check_timestamps=True):
    """
    loads a data file into a SansData obj and returns that.
    Checks to see if data being loaded is 2D; if not, quits

    **Inputs**

    filelist (fileinfo[]): Files to open.

    flip (bool): flip the data up and down

    transpose (bool): transpose the data
    
    check_timestamps (bool): verify that timestamps on file match request

    **Returns**

    output (raw[]): all the entries loaded.

    | 2019-07-26 Brian Maranville
    | 2019-08-09 Brian Maranville adding new stripped sample description
    """

    rawdata = LoadRawSANS(filelist, check_timestamps=check_timestamps)
    sansdata = []
    for r in rawdata:
        sansdata.extend(to_sansdata(r, flip=flip, transpose=transpose))
    return sansdata


@cache
@module
def PixelsToQ(data, beam_center=[None,None], correct_solid_angle=True):
    """
    generate a q_map for sansdata. Each pixel will have 4 values: (qx, qy, q, theta)


    **Inputs**

    data (sans2d): data in

    beam_center {Beam Center Override} (coordinate?): If not blank, will override the beamx and beamy from the datafile.

    correct_solid_angle {Correct solid angle} (bool): Apply correction for mapping
        curved Ewald sphere to flat detector

    **Returns**

    output (sans2d): converted to I vs. Qx, Qy

    2016-04-17 Brian Maranville
    """

    sampleOffset = data.metadata["sample.position"]
    Z = data.metadata["det.dis"] + sampleOffset
    beamx_override, beamy_override = beam_center
    x0 = beamx_override if beamx_override is not None else data.metadata['det.beamx'] #should be close to 64
    y0 = beamy_override if beamy_override is not None else data.metadata['det.beamy'] #should be close to 64
    wavelength = data.metadata['resolution.lmda']
    q0 = (4*np.pi/wavelength)
    shape = data.data.x.shape

    x, y = np.indices(shape) + 1.0 # center of first pixel is 1, 1 (Detector indexing)
    xcenter, ycenter = [(dd + 1.0)/2.0 for dd in shape] # = 64.5 for 128x128 array
    sx = data.metadata['det.pixelsizex'] # cm
    sy = data.metadata['det.pixelsizey']
    sx3 = 10000.0
    sy3 = 10000.0
    # centers of pixels:
    dxbm = sx3*np.tan((x0-xcenter)*sx/sx3)
    dybm = sy3*np.tan((y0-ycenter)*sy/sy3)

    X = sx3*np.tan((x-xcenter)*sx/sx3) - dxbm # in mm in nexus, but converted by loader
    Y = sy3*np.tan((y-ycenter)*sy/sy3) - dybm
    r, theta, q, phi, qx, qy, qz = calculate_Q(X, Y, Z, q0)

    # work on a copy: the input may be a cached result shared with other nodes
    res = data.copy()

    if correct_solid_angle:
        """
        rad = sqrt(dtdis2 + xd^2 + yd^2)
		domega = rad/dtdist
		ratio = domega^3
		xy = xx[ii]*yy[jj]

		data[ii][jj] *= xy*ratio
        """
        xx = (np.cos((x-xcenter)*sx/sx3))**2
        yy = (np.cos((y-ycenter)*sy/sy3))**2
        # cos(2 theta) = sdd/rad, so 1/cos(2 theta)^3 == (rad/sdd)^3 as in IGOR DetCorr.
        # Scale the uncertainty too (IGOR scales data_err by the same factor).
        res.data = res.data * (xx * yy / (np.cos(2*theta)**3))

    # bin corners:
    X_low = sx3*np.tan((x - 0.5 - xcenter)*sx/sx3) - dxbm # in mm in nexus, but converted by loader
    X_high = sx3*np.tan((x + 0.5 - xcenter)*sx/sx3) - dxbm # in mm in nexus, but converted by loader
    Y_low = sy3*np.tan((y - 0.5 - ycenter)*sy/sy3) - dybm
    Y_high = sy3*np.tan((y + 0.5 - ycenter)*sy/sy3) - dybm

    r_low, theta_low, q_low, phi_low, qx_low, qy_low, qz_low = calculate_Q(X_low, Y_low, Z, q0)
    r_high, theta_high, q_high, phi_high, qx_high, qy_high, qz_high = calculate_Q(X_high, Y_high, Z, q0)

    #Adding res.q
    res.q = q
    res.qx = qx
    res.qy = qy
    res.qz = qz
    # bin edges:
    res.qx_low = qx_low
    res.qy_low = qy_low
    res.qx_high = qx_high
    res.qy_high = qy_high

    res.X = X
    res.Y = Y
    res.Z = Z
    res.r = r
    res.metadata['det.beamx'] = x0
    res.metadata['det.beamy'] = y0
    res.qx_min = q0/2.0 * data.metadata['det.pixelsizex']*(0.5 - x0)/ Z
    res.qy_min = q0/2.0 * data.metadata['det.pixelsizex']*(0.5 - y0)/ Z
    res.qx_max = q0/2.0 * data.metadata['det.pixelsizex']*(128.5 - x0)/ Z
    res.qy_max = q0/2.0 * data.metadata['det.pixelsizex']*(128.5 - y0)/ Z
    res.xlabel = "Qx (inv. Angstroms)"
    res.ylabel = "Qy (inv. Angstroms)"
    res.theta = theta

    calculateDQ(res)
    calculateMeanQ(res)
    return res

@cache
@module
def circular_av(data):
    """
    Using a circular average, it converts data to 1D (Q vs. I)


    **Inputs**

    data (sans2d): data in

    **Returns**

    nominal_output (sans1d): converted to I vs. nominal Q

    mean_output (sans1d): converted to I vs. mean Q within integrated region

    2016-04-13 Brian Maranville
    """
    from .draw_annulus_aa import annular_mask_antialiased

    #annular_mask_antialiased(shape, center, inner_radius, outer_radius,
    #                         background_value=0.0, mask_value=1.0, oversampling=8)

    # calculate the change in q that corresponds to a change in pixel of 1
    if data.qx is None:
        raise ValueError("Q is not defined - convert pixels to Q first")

    q_per_pixel = data.qx[1, 0]-data.qx[0, 0] / 1.0

    # for now, we'll make the q-bins have the same width as a single pixel
    step = q_per_pixel
    shape1 = data.data.x.shape
    x0 = data.metadata['det.beamx'] # should be close to 64
    y0 = data.metadata['det.beamy'] # should be close to 64
    sampleOffset = data.metadata["sample.position"]
    L2 = data.metadata["det.dis"] + sampleOffset
    wavelength = data.metadata['resolution.lmda']

    center = (x0, y0)
    Qmax = data.q.max()
    Q = np.arange(step, Qmax, step) # start at first pixel out.
    Q_edges = np.zeros((Q.shape[0] + 1,), dtype="float")
    Q_edges[1:] = Q
    Q_edges += step/2.0 # get a range from step/2.0 to (Qmax + step/2.0)
    r_edges = L2 * np.tan(2.0*np.arcsin(Q_edges * wavelength/(4*np.pi))) / data.metadata['det.pixelsizex']
    Q_mean = []
    Q_mean_error = []
    I = []
    I_error = []
    dx = np.zeros_like(Q, dtype="float")
    for i, qq in enumerate(Q):
        # inner radius is the q we're at right now, converted to pixel dimensions:
        inner_r = r_edges[i]
        # outer radius is the q of the next bin, also converted to pixel dimensions:
        outer_r = r_edges[i+1]
        #print(i, qq, inner_r, outer_r)
        mask = annular_mask_antialiased(shape1, center, inner_r, outer_r)
        if IGNORE_CORNER_PIXELS:
            mask[0, 0] = mask[-1, 0] = mask[-1, -1] = mask[0, -1] = 0.0
        #print("Mask: ", mask)
        integrated_q = uncertainty.sum(data.q*mask.T)
        integrated_intensity = uncertainty.sum(data.data*mask.T)
        #error = getPoissonUncertainty(integrated_intensity)
        #error = np.sqrt(integrated_intensity)
        mask_sum = np.sum(mask)
        if mask_sum > 0.0:
            norm_integrated_intensity = integrated_intensity / mask_sum
            norm_integrated_q = integrated_q / mask_sum
            #error /= mask_sum
        else:
            norm_integrated_intensity = integrated_intensity
            norm_integrated_q = integrated_q

        I.append(norm_integrated_intensity.x) # not multiplying by step anymore
        I_error.append(norm_integrated_intensity.variance)
        Q_mean.append(norm_integrated_q)
        Q_mean_error.append(0.0)

    I = np.array(I, dtype="float")
    I_error = np.array(I_error, dtype="float")
    Q_mean = np.array(Q_mean, dtype="float")
    Q_mean_error = np.array(Q_mean_error, dtype="float")

    nominal_output = Sans1dData(Q, I, dx=dx, dv=I_error, xlabel="Q", vlabel="I",
                        xunits="inv. A", vunits="neutrons")
    nominal_output.metadata = deepcopy(data.metadata)
    nominal_output.metadata['extra_label'] = "_circ"

    mean_output = Sans1dData(Q_mean, I, dx=Q_mean_error, dv=I_error, xlabel="Q", vlabel="I",
                        xunits="inv. A", vunits="neutrons")
    mean_output.metadata = deepcopy(data.metadata)
    mean_output.metadata['extra_label'] = "_circ"

    return nominal_output, mean_output


# Smallest intensity allowed in the IGOR circular average; keeps points visible on log plots
MIN_INTENSITY = 1e-10

@nocache
@module
def circular_av_new(data_sets, q_min=None, q_max=None, q_step=None, mask=None, dQ_method='none', bin_method='IGOR', bin_width=1):
    """
    Using a circular average, it converts data to 1D (Q vs. I)


    **Inputs**

    data_sets (sans2d[]): data in

    q_min (float): minimum Q value for binning (defaults to q_step; reductus binning only)

    q_max (float): maxiumum Q value for binning (defaults to max of q values in data; reductus binning only)

    q_step (float): step size for Q bins (defaults to minimum qx step; reductus binning only)

    mask (int): pixel space array of pixels that should be excluded from the reduction process

    dQ_method (opt:none|IGOR|statistical) : method for calculating dQ

    bin_method (opt:IGOR|reductus) : IGOR uses annuli of constant width in detector
        radius with 3x3 sub-pixels within 100 mm of the beam center and standard error
        of the mean uncertainties (same as CircSectAve.ipf); reductus uses bins of
        constant width in Q with 3x3 oversampling of every pixel and propagated uncertainties

    bin_width (int): width of the annuli in pixels (IGOR binning only)

    **Returns**

    nominal_output (sans1d[]): converted to I vs. nominal Q

    mean_output (sans1d[]): converted to I vs. mean Q within integrated region

    output (sansIQ[]): canonical I vs Q output for sans data.

    | 2019-01-01 Brian Maranville
    | 2019-09-05 Adding mask_width as a temporary way to handle basic masking
    | 2019-12-11 Brian Maranville adding dQ_method opts
    | 2026-10-20 Jeff Krzywon adding IGOR binning, fixed oversampled variance
    | 2026-11-24 Jeff Krzywon Replace mask_width with a mask array
    """

    nominal_output = []
    mean_output = []
    canonical_output = []

    for data in data_sets:
        # adding simple width-based mask around the perimeter:
        mask = np.asarray(mask, dtype=bool) if mask is not None else None
        if mask is None:
            # If no mask is sent, remove the outer 2 pixels from the circular average
            mask = np.zeros(data.data.x.shape, dtype=bool)
            mask[3:-3, 3:-3] = True

        # calculate the change in q that corresponds to a change in pixel of 1
        if data.qx is None:
            raise ValueError("Q is not defined - convert pixels to Q first")

        if bin_method == 'IGOR':
            Q, I, I_sigma, ncells, ddr, (bins, w_sub, p_sub) = circular_average_igor(data, mask, bin_width=bin_width)
            I_var = I_sigma**2
            nq = len(Q)
            nonzero_mask = ncells > 0
            def bin_average(pixel_values):
                v = np.bincount(bins, weights=pixel_values.ravel()[p_sub]*w_sub, minlength=nq)
                v[nonzero_mask] /= ncells[nonzero_mask]
                return v
            Q_mean = bin_average(data.meanQ)
            ShadowFactor = bin_average(data.shadow_factor)
            if dQ_method == 'IGOR':
                Q_mean, Q_mean_error, ShadowFactor = calculateDQ_IGOR(data, Q, del_r=ddr)
            elif dQ_method == 'statistical':
                Q_var_contrib = (data.meanQ.ravel()[p_sub] - Q_mean[bins])**2 + data.dq_para.ravel()[p_sub]**2
                Q_var = np.bincount(bins, weights=Q_var_contrib*w_sub, minlength=nq)
                Q_var[nonzero_mask] /= ncells[nonzero_mask]
                Q_mean_error = np.sqrt(Q_var)
            else:
                Q_mean_error = np.zeros_like(Q)
        else:
            Q, I, I_var, Q_mean, Q_mean_error, ShadowFactor = circular_average_oversampled(
                data, mask, q_min=q_min, q_max=q_max, q_step=q_step, dQ_method=dQ_method)

        # Zero or negative intensities (including empty annuli) cannot be shown on a log plot
        I = np.where(I > 0, I, MIN_INTENSITY)

        nominal_output_x = Sans1dData(Q, I, dx=Q_mean_error, dv=I_var, xlabel="Q", vlabel="I",
                            xunits="inv. A", vunits="neutrons")
        nominal_output_x.metadata = deepcopy(data.metadata)
        nominal_output_x.metadata['extra_label'] = "_circ"
        nominal_output.append(nominal_output_x)

        mean_output_x = Sans1dData(Q_mean, I, dx=Q_mean_error, dv=I_var, xlabel="Q", vlabel="I",
                            xunits="inv. A", vunits="neutrons")
        mean_output_x.metadata = deepcopy(data.metadata)
        mean_output_x.metadata['extra_label'] = "_circ"
        mean_output.append(mean_output_x)

        canonical_output.append(SansIQData(I, np.sqrt(I_var), Q, Q_mean_error, Q_mean, ShadowFactor, metadata=deepcopy(data.metadata)))

    return nominal_output, mean_output, canonical_output


@cache
@module
def sector_cut(data, sector=[0.0, 90.0], mirror=True):
    """
    Using annular averging, it converts data to 1D (Q vs. I)
    over a particular angle range


    **Inputs**

    data (sans2d): data in

    sector (range:sector_centered): angle and opening of sector cut (radians)

    mirror (bool): extend sector cut on both sides of origin
        (when false, integrates over a single cone centered at angle)

    **Returns**

    nominal_output (sans1d): converted to I vs. nominal Q

    mean_output (sans1d): converted to I vs. mean Q within integrated region

    2016-04-15 Brian Maranville
    """
    from .draw_annulus_aa import sector_cut_antialiased

    if sector is None:
        sector = [0.0, 90.0]

    #annular_mask_antialiased(shape, center, inner_radius, outer_radius,
    #                         background_value=0.0, mask_value=1.0, oversampling=8)

    # calculate the change in q that corresponds to a change in pixel of 1
    q_per_pixel = data.qx[1, 0]-data.qx[0, 0] / 1.0

    # for now, we'll make the q-bins have the same width as a single pixel
    step = q_per_pixel
    shape1 = data.data.x.shape
    x0 = data.metadata['det.beamx'] # should be close to 64
    y0 = data.metadata['det.beamy'] # should be close to 64
    apOff = data.metadata["sample.position"]
    L2 = data.metadata["det.dis"] + apOff
    wavelength = data.metadata['resolution.lmda']

    center = (x0, y0)
    Qmax = data.q.max()
    Q = np.arange(step, Qmax, step) # start at first pixel out.
    Q_edges = np.zeros((Q.shape[0] + 1,), dtype="float")
    Q_edges[1:] = Q
    Q_edges += step/2.0 # get a range from step/2.0 to (Qmax + step/2.0)
    r_edges = L2 * np.tan(2.0*np.arcsin(Q_edges * wavelength/(4*np.pi))) / data.metadata['det.pixelsizex']
    Q_mean = []
    Q_mean_error = []
    I = []
    I_error = []
    dx = np.zeros_like(Q, dtype="float")
    angle, width = sector
    start_angle = np.radians(angle - width/2.0)
    end_angle = np.radians(angle + width/2.0)
    for i, qq in enumerate(Q):
        # inner radius is the q we're at right now, converted to pixel dimensions:
        inner_r = r_edges[i]
        # outer radius is the q of the next bin, also converted to pixel dimensions:
        outer_r = r_edges[i+1]
        #print(i, qq, inner_r, outer_r)
        mask = sector_cut_antialiased(shape1, center, inner_r, outer_r, start_angle=start_angle, end_angle=end_angle, mirror=mirror)
        if IGNORE_CORNER_PIXELS:
            mask[0, 0] = mask[-1, 0] = mask[-1, -1] = mask[0, -1] = 0.0
        #print("Mask: ", mask)
        integrated_q = uncertainty.sum(data.q*mask.T)
        integrated_intensity = uncertainty.sum(data.data*mask.T)
        #error = getPoissonUncertainty(integrated_intensity)
        #error = np.sqrt(integrated_intensity)
        mask_sum = np.sum(mask)
        if mask_sum > 0.0:
            norm_integrated_intensity = integrated_intensity / mask_sum
            norm_integrated_q = integrated_q / mask_sum
            #error /= mask_sum
        else:
            norm_integrated_intensity = integrated_intensity
            norm_integrated_q = integrated_q

        I.append(norm_integrated_intensity.x) # not multiplying by step anymore
        I_error.append(norm_integrated_intensity.variance)
        Q_mean.append(norm_integrated_q)
        Q_mean_error.append(0.0)

    I = np.array(I, dtype="float")
    I_error = np.array(I_error, dtype="float")
    Q_mean = np.array(Q_mean, dtype="float")
    Q_mean_error = np.array(Q_mean_error, dtype="float")

    nominal_output = Sans1dData(Q, I, dx=dx, dv=I_error, xlabel="Q", vlabel="I",
                        xunits="inv. A", vunits="neutrons")
    nominal_output.metadata = deepcopy(data.metadata)
    nominal_output.metadata['extra_label'] = "_%.1f" % (angle,)

    mean_output = Sans1dData(Q_mean, I, dx=Q_mean_error, dv=I_error, xlabel="Q", vlabel="I",
                        xunits="inv. A", vunits="neutrons")
    mean_output.metadata = deepcopy(data.metadata)
    mean_output.metadata['extra_label'] = "_%.1f" % (angle,)

    return nominal_output, mean_output


@module
def rescale_1d(data, scale=1.0, dscale=0.0):
    """
    Multiply 1d data by a scale factor

    **Inputs**

    data (sans1d): data in

    scale (scale*) : amount to scale, one for each dataset

    dscale {Scale err} (float*:<0,inf>) : scale uncertainty for gaussian error propagation

    **Returns**

    output (sans1d) : scaled data

    2016-04-17 Brian Maranville
    2026-01-07 Jeff Krzywon
    """
    from reductus.dataflow.lib import err1d

    data.v, data.dv = err1d.mul(data.v, data.dv, scale, dscale**2)
    
    return data


@module
def shift_1d(data, shift=1.0, dshift=0.0):
    """
    Shift 1d data by a scale factor

    **Inputs**

    data (sans1d): data in

    shift (float) : amount to shift, one for each dataset

    dshift {Scale err} (float:<0,inf>) : scale uncertainty for gaussian error propagation

    **Returns**

    output (sans1d) : shifted data

    2025-08-05 Jeff Krzywon
    """
    from reductus.dataflow.lib import err1d

    data.v, data.dv = err1d.add(data.v, data.dv, shift, dshift**2)

    return data


@module
def correct_detector_efficiency(sansdata):
    """
    Given a SansData object, corrects for the efficiency of the detection process

    **Inputs**

    sansdata (sans2d): data in

    **Returns**

    output (sans2d): corrected for efficiency

    | 2016-08-04 Brian Maranville and Andrew Jackson
    | 2019-12-13 updated to detector coordinates
    """

    sampleOff = sansdata.metadata["sample.position"]
    Z = sansdata.metadata["det.dis"] + sampleOff # cm
    lambd = sansdata.metadata["resolution.lmda"]
    shape = sansdata.data.x.shape
    x0 = sansdata.metadata['det.beamx'] #should be close to 64
    y0 = sansdata.metadata['det.beamy'] #should be close to 64
    xcenter, ycenter = [(dd + 1.0)/2.0 for dd in shape]

    x, y = np.indices(shape) + 1.0 # detector coordinates

    sx = sansdata.metadata['det.pixelsizex'] # cm
    sy = sansdata.metadata['det.pixelsizey']
    sx3 = 1000.0 # constant, = 10000(mm) = 1000 cm; not in the nexus file for some reason.
    sy3 = 1000.0 # (cm) also not in the nexus file 
    # centers of pixels:
    dxbm = sx3*np.tan((x0-xcenter)*sx/sx3)
    dybm = sy3*np.tan((y0-ycenter)*sy/sy3)

    X = sx3*np.tan((x-xcenter)*sx/sx3) - dxbm # in mm in nexus, but converted by loader
    Y = sy3*np.tan((y-ycenter)*sy/sy3) - dybm
    r = np.sqrt(X**2+Y**2)
    # IGOR DetEffCorr (WorkFileUtils.ipf) uses the full scattering angle,
    # theta = atan(r/sdd), i.e. the angle of incidence on the detector face,
    # not the half-angle.
    theta_det = np.arctan2(r, Z)

    stAl = 0.00967*lambd*0.8 # dimensionless, constants from JGB memo
    stHe = 0.146*lambd*2.5

    ff = (np.exp(-stAl/np.cos(theta_det))/np.exp(-stAl)
          * np.expm1(-stHe/np.cos(theta_det))/np.expm1(-stHe))

    res = sansdata.copy()
    res.data = res.data/ff

    # the angle used for this correction is relative to the beam center;
    # leave the q-relevant theta alone.
    res.theta = copy(sansdata.theta)

    return res



def correct_large_angle_transmission(sansdata, trans, align_by="none"):
    """
    Correct for the longer path length through the sample at large
    scattering angles (angle-dependent transmission).  Direct port of
    LargeAngleTransmissionCorr() in IGOR WorkFileUtils.ipf, which IGOR
    applies by default to SAM and EMP (but not BGD) as they are loaded
    into a work file.

    **Inputs**

    sansdata (sans2d[]): data in

    trans (params[]?): transmission of the data (sample or empty cell
    relative to open beam). No correction is applied when missing.

    align_by (str): for multiple inputs, match data and transmission by this
    metadata value (use "none" to align by position in the list)

    **Returns**

    output (sans2d[]): corrected data

    | 2026-10-20 Jeff Krzywon port of IGOR LargeAngleTransmissionCorr
    """
    output = []
    for d, t in pair_data_with_params(sansdata, trans, align_by=align_by):
        if t is None:
            output.append(d)
            continue
        T = float(t.params.get('factor', 1.0))
        T_err = np.sqrt(float(t.params.get('factor_variance', 0.0)))
        if T <= 0:
            T = 1.0  # IGOR resets a zero transmission to 1
        X, Y, Z = beam_relative_coordinates(d)
        cos_th = np.cos(np.arctan2(np.sqrt(X**2 + Y**2), Z))
        uval = -np.log(T)
        arg = (1.0 - cos_th)/cos_th
        if uval < 0.01:
            correction = 1.0 - 0.5*uval*arg
        else:
            with np.errstate(divide='ignore', invalid='ignore'):
                exact = -np.expm1(-uval*arg)/(uval*arg)
            correction = np.where(cos_th > 0.99, 1.0 - 0.5*uval*arg, exact)
        if T == 1.0:
            corr_err = np.zeros_like(correction)
        else:
            corr_err = np.abs((1.0/T)*(arg/2 - arg**2/3*uval + arg**3/8*uval**2 - arg**4/30*uval**3))*T_err
        res = d.copy()
        res.data = res.data / Uncertainty(correction, corr_err**2)
        output.append(res)
    return output


@module
def correct_dead_time(sansdata, deadtime=1.0e-6):
    """
    Correct for the detector recovery time after each detected event
    (suppresses counts as count rate increases)

    **Inputs**

    sansdata (sans2d): data in

    deadtime (float): detector dead time (nonparalyzing?)

    **Returns**

    output (sans2d): corrected for dead time

    2010-01-03 Andrew Jackson?
    2026-05-22 Jeff Krzywon
    """
    # Always use the in-file deadtime over any hard-coded table
    if sansdata.metadata.get("det.dead_time", None) is not None:
        deadtime = sansdata.metadata["det.dead_time"]

    run_time = sansdata.metadata["run.rtime"]
    # use plain counts: IGOR treats the dead time scale as exact; summing the
    # Uncertainty object would make dscale an Uncertainty and inflate the variance
    total_counts = np.sum(sansdata.data.x)

    dscale = 1.0/(1.0-deadtime*(total_counts/run_time))

    result = sansdata.copy()
    result.data *= dscale
    return result

@module
def monitor_normalize(sansdata, mon0=1e8):
    """"
    Given a SansData object, normalize the data to the provided monitor

    **Inputs**

    sansdata (sans2d): data in

    mon0 (float): provided monitor

    **Returns**

    output (sans2d): corrected for dead time

    | 2010-01-01 Andrew Jackson?
    | 2026-10-20 Jeff Krzywon update monitor metadata like IGOR Raw_to_work
    """
    monitor = sansdata.metadata['run.moncnt']
    res = sansdata.copy()
    res.data *= mon0/monitor
    # As in IGOR Raw_to_work: the true monitor is kept (run.savmon) and the
    # monitor count becomes the normalization value.  Downstream steps that use
    # run.moncnt (absolute_scaling, addSimple) then see consistent values.
    res.metadata['run.savmon'] = monitor
    res.metadata['run.moncnt'] = mon0
    if res.metadata.get('run.detcnt', None) is not None:
        res.metadata['run.detcnt'] = res.metadata['run.detcnt']*mon0/monitor
    return res

@module
def generate_transmission(in_beam, empty_beam, integration_box=[55, 74, 53, 72], align_by="run.configuration", auto_integrate=True, margin=5):
    """
    To calculate the transmission, we integrate the intensity in a box
    for a measurement with the substance in the beam and with the substance
    out of the beam and take their ratio. The box is definied by xmin, xmax
    and ymin, ymax, I start counting at (0, 0).

    Coords are taken with reference to bottom left of the image.

    **Inputs**

    in_beam (sans2d[]): measurement with sample in the beam

    empty_beam (sans2d[]): measurement with no sample in the beam

    integration_box (range:xy): region over which to integrate

    align_by (str): for multiple in_beam and empty_beam, line up by this metadata key
    use "none" to align by positional order

    auto_integrate (bool): automatically select integration region

    margin {Box margin, width = 4*gauss_width + 2*margin:} (int): Extra margin 
    to add to automatically calculated peak width in x and y

    **Returns**

    output (params[]): calculated transmission for the integration area

    | 2017-02-29 Brian Maranville
    | 2019-06-03 Adding auto-integrate, Brian Maranville
    | 2019-08-14 Adding metadata for grouping later, Brian Maranville
    | 2019-08-22 Adding align_by for inputs, Brian Maranville
    """
    
    if align_by.lower() in ["", "none"]:
        if len(in_beam) != len(empty_beam):
            raise ValueError("number of in_beam must match number of empty_beam when align_by is none")
        output = []
        for ib, eb in zip(in_beam, empty_beam):
            output.append(generate_transmission(ib, eb, integration_box=integration_box, auto_integrate=auto_integrate, margin=margin))
        return output
    else:
        eb_lookup = dict([(get_compound_key(eb.metadata, align_by), eb) for eb in empty_beam])
        output = []
        for ib in in_beam:
            eb = eb_lookup.get(get_compound_key(ib.metadata, align_by), None)
            output.append(generate_transmission(ib, eb, integration_box=integration_box, auto_integrate=auto_integrate, margin=margin))
        return output


def subtract(subtrahend, minuend, align_by='run.configuration'):
    """
    Algebraic subtraction of datasets pixel by pixel

    **Inputs**

    subtrahend (sans2d[]): a in (a-b) = c

    minuend (sans2d[]?): b in (a-b) = c, defaults to zero

    align_by (str): for multiple inputs, subtract minuend that matches subtrahend
    for this metadata value 
    (use "none" to align each subtrahend and minuend by position in the data list)

    **Returns**

    output (sans2d[]): c in (a-b) = c

    | 2010-01-01 unknown
    | 2019-08-14 Brian Maranville adding group by config
    """

    if not minuend or len(minuend) == 0:
        return subtrahend
    elif len(minuend) == 1:
        return [s - minuend[0] for s in subtrahend]
    elif align_by.lower() != "none":
        # make lookup:
        align_lookup = dict([(get_compound_key(m.metadata, align_by), m) for m in minuend])
        return [(s - align_lookup[get_compound_key(s.metadata, align_by)]) for s in subtrahend]
    else:
        return [(s - m) for s,m in itertools.zip_longest(subtrahend, minuend, fillvalue=0.0)]

@module
def product(data, factor_param, align_by="none"):
    """
    Algebraic multiplication of dataset

    **Inputs**

    data (sans2d[]): data in (a)

    factor_param (params[]?): multiplication factor (b), defaults to 1

    align_by (str): for multiple inputs, multiply data that matches factor_param with this 
    metadata value

    **Returns**

    output (sans2d[]): result (c in a*b = c)

    | 2010-01-02 unknown
    | 2019-07-27 Brian Maranville
    """
    # follow broadcast rules:
    if not factor_param or len(factor_param) == 0:
        return data

    # Make lists of factors and data match in length
    if len(factor_param) == 1:
        # Scaling multiple empty cells by a single transmission
        factor_param = factor_param * len(data)
    elif len(data) == 1:
        # Scaling an empty cell by multiple transmission values
        data = data*len(factor_param)
    elif len(data) // len(factor_param) == 0 or len(factor_param) // len(data) == 0:
        # Scaling multiple empty cells by multiple transmission values,
        large, small = (data, factor_param) if len(data) > len(factor_param) else (factor_param, data)
        small = small * int(len(large) / len(small))
        data, factor_param = (large, small) if len(data) > len(factor_param) else (small, large)

    if align_by.lower() != "none":
        # make lookup:
        align_lookup = dict([(get_compound_key(f.params, align_by), Uncertainty(f.params.get('factor', 1.0), f.params.get('factor_variance', 0.0))) for f in factor_param])
        return [(d * align_lookup[get_compound_key(d.metadata, align_by)]) for d in data]
    else:
        return [d * Uncertainty(f.params.get('factor', 1.0), f.params.get('factor_variance', 0.0)) for d,f in zip(data, factor_param)]

@module
def divide(data, factor_param):
    """
    Algebraic multiplication of dataset

    **Inputs**

    data (sans2d): data in (a)

    factor_param (params): denominator factor (b), defaults to 1

    **Returns**

    output (sans2d): result (c in a*b = c)

    2010-01-01 unknown
    """
    if factor_param is not None:
        return data.__truediv__(Uncertainty(factor_param.params.get('factor', 1.0), factor_param.params.get('factor_variance', 0.0)))
    else:
        return data


@cache
@module
def correct_detector_sensitivity(sansdata, sensitivity):
    """"
    Given a SansData object and an sensitivity map generated from a div,
    correct for the efficiency of the detector. Recall that sensitivities are
    generated by taking a measurement of plexiglass and dividing by the
    mean value

    **Inputs**

    sansdata (sans2d): data in (a)

    sensitivity (sans2d): data in (b)

    **Returns**

    output (sans2d): result c in a/b = c

    2026-04-24 Jeff Krzywon
    """
    res = sansdata.copy()
    # If no sensitivity file, do not scale the data
    res.data /= sensitivity.data if sensitivity else 1

    return res


@cache
@module
def correct_attenuation(sample, instrument="NG7"):
    """
    Divide by the attenuation factor from the lookup tables for the instrument

    **Inputs**

    sample (sans2d): measurement

    instrument (opt:NG7|NGB|NGB30): instrument name

    **Returns**

    atten_corrected (sans2d): corrected measurement
    """
    denominator = attenuation_factor(sample, instrument)
    atten_corrected = sample.copy()
    atten_corrected.attenuation_corrected = True
    atten_corrected.data /= denominator
    return atten_corrected


@cache
@module
def absolute_scaling(empty, sample, Tsam, div, instrument="NG7", integration_box=[55, 74, 53, 72], auto_box=True, margin=5):
    """
    Calculate absolute scaling

    Coords are taken with reference to bottom left of the image.

    **Inputs**

    sample (sans2d): measurement with sample in the beam

    div (sans2d): DIV measurement

    Tsam (params): sample transmission

    empty (sans2d): measurement with no sample in the beam

    instrument (opt:NG7|NGB|NGB30): instrument name, should be NG7 or NG3

    integration_box (range:xy): region over which to integrate

    auto_box (bool): automatically select integration region

    margin {Box margin, width = 4*gauss_width + 2*margin:} (int): Extra margin 
    to add to automatically calculated peak width in x and y

    **Returns**

    output (sans2d): data on absolute scale

    params (params): parameter outputs

    | 2017-01-13 Andrew Jackson
    | 2019-07-04 Brian Maranville
    | 2019-07-14 Brian Maranville
    | 2025-07-17 Jeff Krzywon
    """
        # data (that is going through reduction), empty beam,
    # div, Transmission of the sample, instrument(NG3.NG5, NG7)
    # ALL from metadata
    monCnt = empty.metadata['run.moncnt']
    sampleOff = empty.metadata["sample.position"]
    sdd = empty.metadata["det.dis"] + sampleOff # already in cm
    pixel = empty.metadata['det.pixelsizex'] # already in cm
    wavelength = empty.metadata['resolution.lmda']

    if not empty.attenuation_corrected:
        # Same lookup as correct_attenuation (file tables / instrument from file),
        # so the open beam is not looked up in the wrong (default NG7) table.
        attenTrans = attenuation_factor(empty, instrument)
    else:
        # If empty is already corrected for attenuation, don't do it here:
        attenTrans = Uncertainty(1.0, 0.0)

    #-------------------------------------------------------------------------------------#

    # Correct empty beam by the sensitivity
    if div is not None:
        data = empty.data/div.data
    else:
        data = empty.data
    # Then take the sum in XY box, including stat. error
    if auto_box:
        height, x, y, width_x, width_y = moments(empty.data.x)
        center_x = x + 0.5
        center_y = y + 0.5

        xmin = int(max(0, np.floor(center_x - width_x*2.0) - margin))
        xmax = int(min(empty.data.shape[0], np.ceil(center_x + width_x*2.0) + margin))
        ymin = int(max(0, np.floor(center_y - width_y*2.0) - margin))
        ymax = int(min(empty.data.shape[1], np.ceil(center_y + width_y*2.0) + margin))
    
    else:
        xmin, xmax, ymin, ymax = map(int, integration_box)

    detCnt = np.sum(data[xmin:xmax+1, ymin:ymax+1])
    print("DETCNT: ", detCnt)
    print('attentrans: ', attenTrans)
    print('monCnt: ', monCnt)

    #------End Result-------#
    # Compute kappa = incident intensity * solid angle of the pixel, per
    # sample monitor count.  IGOR (ProtocolAsPanel.ipf) uses
    #     kappa = detCnt/attenTrans * 1e8/monCnt * (pixel/sdd)^2
    # because the sample work file is always normalized to 1e8 monitor.  Use
    # the sample's own monitor value instead of the literal 1e8, so the result
    # equals IGOR for monitor-normalized data (run.moncnt == 1e8) and is still
    # correct for data that were not normalized.  monitor_normalize updates
    # run.moncnt, so a normalized open beam is not normalized twice.
    sample_mon = sample.metadata['run.moncnt']
    kappa = detCnt / attenTrans * sample_mon / monCnt * (pixel/sdd)**2
    print("Kappa: ", kappa.x, "+/-", np.sqrt(kappa.variance))

    Tsam_factor = Uncertainty(Tsam.params['factor'], Tsam.params['factor_variance'])
    print('Tsam_factor: ', Tsam_factor.x)

    #-----Using Kappa to Scale data-----#
    Dsam = sample.metadata['sample.thk']
    ABS = sample.__mul__(1/(kappa*Dsam*Tsam_factor))
    ABS.metadata['sample.trans'] = f"{Tsam_factor.x:.3f} ({Tsam_factor.variance})"

    params = OrderedDict([
        ("DETCNT", detCnt.x),
        ("attentrans", attenTrans.x),
        ("monCnt", monCnt),
        ("kappa", kappa.x),
        ("Dsam", Dsam),
        ("box_used", {"xmin": xmin, "xmax": xmax, "ymin": ymin, "ymax": ymax})
    ])
    #------------------------------------
    return ABS, Parameters(params)

@cache
@module
def patchData(data1, data2, xmin=55, xmax=74, ymin=53, ymax=72):
    """
    Copies data from data2 to data1 within the defined patch region
    (often used for processing DIV files)

    **Inputs**

    data1 (sans2d): measurement to be patched

    data2 (sans2d): measurement to get the patch from

    xmin (int): left pixel of patch box

    xmax (int): right pixel of patch box

    ymin (int): bottom pixel of patch box

    ymax (int): top pixel of patch box

    **Returns**

    patched (sans2d): data1 with patch applied from data2

    """

    patch_slice = (slice(xmin, xmax+1), slice(ymin, ymax+1))
    output = data1.copy()
    output.data[patch_slice] = data2.data[patch_slice]
    return output

@cache
@module
def addSimple(data):
    """
    Naive addition of counts and monitor from different datasets,
    assuming all datasets were taken under identical conditions
    (except for count time)

    Just adds together count time, counts and monitor.

    Use metadata from first dataset for output.

    **Inputs**

    data (sans2d[]): measurements to be added together

    **Returns**

    sum (sans2d): sum of inputs

    2017-06-29  Brian Maranville
    """

    output = data[0].copy()
    if len(data) > 1 and all('run.savmon' in d.metadata for d in data):
        # Data already monitor normalized: re-weight by the true monitors so the
        # result is the summed counts normalized to the total monitor, as
        # IGOR Add_raw_to_work does (sum raw, then scale to 1e8 / total monitor).
        total_mon = sum(d.metadata['run.savmon'] for d in data)
        output.data = data[0].data * (data[0].metadata['run.savmon']/total_mon)
        output.metadata['run.detcnt'] = data[0].metadata['run.detcnt'] * data[0].metadata['run.savmon']
        for d in data[1:]:
            output.data += d.data * (d.metadata['run.savmon']/total_mon)
            output.metadata['run.rtime'] += d.metadata['run.rtime']
            output.metadata['run.detcnt'] += d.metadata['run.detcnt'] * d.metadata['run.savmon']
        output.metadata['run.detcnt'] /= total_mon
        output.metadata['run.savmon'] = total_mon
        return output
    for d in data[1:]:
        output.data += d.data
        output.metadata['run.moncnt'] += d.metadata['run.moncnt']
        output.metadata['run.rtime'] += d.metadata['run.rtime']
        output.metadata['run.detcnt'] += d.metadata['run.detcnt']
    return output


@module
def groupAddData(data, group_by="run.configuration,sample.description"):
    """
    Addition of counts and monitor from different datasets,
    assuming all datasets were taken under identical conditions
    (except for count time)

    Groups by the metadata fields in "group_by" (comma-separated)
    e.g. all data with the same sample.description and run.configuration
    will be added together for group_by="run.configuration,sample.description"

    Use "group_by" = "none" to just add all together (like addSimple)

    Use metadata from first dataset in each group for output.

    **Inputs**

    data (sans2d[]): measurements to be added together

    group_by {Group by} (str): grouping key from metadata

    **Returns**

    sum (sans2d[]): sum of inputs, grouped

    2017-06-29  Brian Maranville
    """

    groups = OrderedDict()
    for d in data:
        key = get_compound_key(d.metadata, group_by)
        groups.setdefault(key, [])
        groups[key].append(d)
    
    output = [addSimple(g) for g in groups.values()]
    return output

@cache
@module
def makeDIV(data1, data2, patchbox=(55, 74, 53, 72)):
    """
    Use data2 to patch the beamstop from data1 within the defined box, then
    divide by total counts and multiply by number of pixels.

    **Inputs**

    data1 (sans2d): base measurement (to be patched and normalized)

    data2 (sans2d): measurement to get the patch from

    patchbox (range:xy): box to apply the patch in

    **Returns**

    DIV (sans2d): data1 with patch applied from data2 and normalized

    2016-04-20 Brian Maranville
    """

    print("patchbox:", patchbox)
    xmin, xmax, ymin, ymax = map(int, patchbox)

    DIV = patchData(data1, data2, xmin=xmin, xmax=xmax, ymin=ymin, ymax=ymax)

    DIV.data = DIV.data / np.sum(DIV.data) * DIV.data.x.size

    return DIV

@module
def radialToCylindrical(data, theta_offset = 0.0, oversample_th = 2.0, oversample_r = 2.0):
    """
    Convert radial data to cylindrical coordinates

    **Inputs**

    data (sans2d): data to be transformed

    theta_offset (float): move the bounds of the output from the default (0 to 360 deg)

    oversample_th (float): oversampling in theta (to increase fidelity of output)

    oversample_r (float): oversampling in r

    **Returns**

    cylindrical (sans2d): transformed data

    mask (sans2d): normalization array

    2017-05-26 Brian Maranville
    """

    from .cylindrical import ConvertToCylindrical

    if data.qx is None or data.qy is None:
        xmin = -data.metadata['det.beamx']
        xmax = xmin + 128
        ymin = -data.metadata['det.beamy']
        ymax = ymin + 128
    else:
        xmin = data.qx.min()
        xmax = data.qx.max()
        ymin = data.qy.min()
        ymax = data.qy.max()

    print(xmin, xmax, ymin, ymax)
    _, normalization, normalized, extent = ConvertToCylindrical(data.data.x.T, xmin, xmax, ymin, ymax, theta_offset=theta_offset, oversample_th=oversample_th, oversample_r=oversample_r)

    output = data.copy()
    output.aspect_ratio = None
    output.data = Uncertainty(normalized.T, normalized.T)

    mask = data.copy()
    mask.aspect_ratio = None
    mask.data = Uncertainty(normalization.T, normalization.T)

    if data.qx is not None:
        output.qx = np.linspace(extent[0], extent[1], normalized.shape[1])
        # abusing the qx property here to mean "other x"
        mask.qx = output.qx.copy()
        output.xlabel = mask.xlabel = "theta (degrees)"

    if data.qy is not None:
        output.qy = np.linspace(extent[2], extent[3], normalized.shape[0])
        # abusing the qy property here to mean "other y"
        mask.qy = output.qy.copy()
        output.ylabel = mask.ylabel = "Q (inv. Angstrom)"

    return output, mask

@module
def sliceData(data, slicebox=[None,None,None,None]):
    """
    Sum 2d data along both axes and return 1d datasets

    **Inputs**

    data (sans2d) : data in
    
    slicebox (range?:xy): region over which to integrate (in data coordinates)

    **Returns**

    xout (sans1d) : xslice

    yout (sans1d) : yslice

    2018-04-20 Brian Maranville
    """
    
    if slicebox is None:
        slicebox = [None, None, None, None]
    xmin, xmax, ymin, ymax = slicebox
    
    res = data.copy()
    if data.qx is None or data.qy is None:
        # then use pixels
        xslice = slice(int(np.ceil(xmin)) if xmin is not None else None, int(np.floor(xmax)) if xmax is not None else None)
        yslice = slice(int(np.ceil(ymin)) if ymin is not None else None, int(np.floor(ymax)) if ymax is not None else None)
        x_in = np.arange(data.data.x.shape[0])
        y_in = np.arange(data.data.x.shape[1])
        x_out = x_in[xslice]
        y_out = y_in[yslice]
        dx = np.zeros_like(x_out)
        dy = np.zeros_like(y_out)
        
    else:
        # then use q-values
        qxmin = data.qx_min if data.qx_min is not None else data.qx.min()
        qxmax = data.qx_max if data.qx_max is not None else data.qx.max()
        qx_in = np.linspace(qxmin, qxmax, data.data.x.shape[0])
        qymin = data.qy_min if data.qy_min is not None else data.qy.min()
        qymax = data.qy_max if data.qy_max is not None else data.qy.max()
        qy_in = np.linspace(qymin, qymax, data.data.x.shape[1])
        
        xslice = slice(get_index(qx_in, xmin), get_index(qx_in, xmax))
        yslice = slice(get_index(qy_in, ymin), get_index(qy_in, ymax))
        x_out = qx_in[xslice]
        y_out = qy_in[yslice]
        dx = np.zeros_like(x_out)
        dy = np.zeros_like(y_out)
        
    dataslice = (xslice, yslice)
    x_sum = uncertainty.sum(data.data[dataslice], axis=1)
    y_sum = uncertainty.sum(data.data[dataslice], axis=0)
    
    x_output = Sans1dData(x_out, x_sum.x, dx=dx, dv=x_sum.variance, xlabel=data.xlabel, vlabel="I",
                    xunits="", vunits="neutrons", metadata=data.metadata)
    y_output = Sans1dData(y_out, y_sum.x, dx=dy, dv=y_sum.variance, xlabel=data.ylabel, vlabel="I",
                    xunits="", vunits="neutrons", metadata=data.metadata)
                        
    return x_output, y_output

@nocache
@module
def transmissionDecay(data, slicebox=[None,None,None,None], autosort=True):
    """
    Sum 2d data along in the box and return intensity vs time

    **Inputs**

    data (sans2d[]) : data in
    
    slicebox (range?:xy): region over which to integrate (in data coordinates)

    autosort (bool): sort results by time

    **Returns**

    sum (sans1d) : integrated counts vs. middle of count time (average of start and end times)

    2018-04-24 Brian Maranville
    """
    import datetime, iso8601
    if slicebox is None:
        slicebox = [None, None, None, None]
    xmin, xmax, ymin, ymax = slicebox
    
    times = []
    sums = []
    sums_variance = []
    for dataset in data:
        box_sum = sumBox(dataset, xmin, xmax, ymin, ymax)
        sums.append(box_sum.x)
        sums_variance.append(box_sum.variance)
        start_time = iso8601.parse_date(dataset.metadata['start_time'])
        end_time = iso8601.parse_date(dataset.metadata['end_time'])
        avg_time = (end_time - start_time)/2.0 + start_time
        times.append(avg_time.timestamp())
    
    xdata = np.array(times)
    dxdata = np.zeros_like(xdata)

    ydata = np.array(sums)
    dydata = np.array(sums_variance)
    if autosort:
        sorting_indices = np.argsort(xdata)
        xdata = xdata[sorting_indices]
        dxdata = dxdata[sorting_indices]
        ydata = ydata[sorting_indices]
        dydata = dydata[sorting_indices]


    output = Sans1dData(xdata, ydata, dx=dxdata, dv=dydata, xlabel='time', vlabel="I",
                    xunits="s", vunits="neutrons", xscale="time", metadata=data[0].metadata)
    
    return output

    
@cache
@module
def SuperLoadSANS(filelist=None, do_det_eff=True, do_deadtime=True,
                  deadtime=1.0e-6, do_mon_norm=True, do_atten_correct=True, mon0=1e8,
                  check_timestamps=True):
    """
    loads a data file into a SansData obj, and performs common reduction steps
    Checks to see if data being loaded is 2D; if not, quits


    **Inputs**

    filelist (fileinfo[]): Files to open.

    do_det_eff {Detector efficiency corr.} (bool): correct detector efficiency

    do_deadtime {Dead time corr.} (bool): correct for detector efficiency drop due to detector dead time

    deadtime {Dead time value} (float): value of the dead time in the calculation above

    do_atten_correct {Attenuation correction} (bool): correct intensity for the attenuators in the beam

    do_mon_norm {Monitor normalization} (bool): normalize data to a provided monitor value

    mon0 (float): provided monitor
    
    check_timestamps (bool): verify that timestamps on file match request

    **Returns**

    output (sans2d[]): all the entries loaded.

    | 2018-04-21 Brian Maranville
    | 2019-12-11 Changed loader to include sample aperture offset position
    """
    data = LoadSANS(filelist, flip=False, transpose=False, check_timestamps=check_timestamps)

    if do_det_eff:
        data = [correct_detector_efficiency(d) for d in data]
    if do_deadtime:
        data = [correct_dead_time(d, deadtime=deadtime) for d in data]
    if do_mon_norm:
        data = [monitor_normalize(d, mon0=mon0) for d in data]
    if do_atten_correct:
        data = [correct_attenuation(d) for d in data]

    return data


@cache
@module
def SuperLoadAndSortSANS(filelist=None, do_det_eff=True, do_deadtime=True,
                         deadtime=3.4e-6, do_mon_norm=True, do_atten_correct=True, mon0=1e8,
                         check_timestamps=True, subsort="sample.labl", add_scattering=True,
                         trans_sort="run.configuration"):
    """
    loads data files into SansData objects, performs common reduction steps, and sorts the
    data into the different measurement types (SuperLoadSANS followed by autosort)

    **Inputs**

    filelist (fileinfo[]): Files to open.

    do_det_eff {Detector efficiency corr.} (bool): correct detector efficiency

    do_deadtime {Dead time corr.} (bool): correct for detector efficiency drop due to detector dead time

    deadtime {Dead time value} (float): value of the dead time in the calculation above

    do_atten_correct {Attenuation correction} (bool): correct intensity for the attenuators in the beam

    do_mon_norm {Monitor normalization} (bool): normalize data to a provided monitor value

    mon0 (float): provided monitor

    check_timestamps (bool): verify that timestamps on file match request

    subsort (str): key on which to order subitems within output lists

    add_scattering {Add sample scatterings together} (bool): Add sample scatterings, within
    group defined by subsort key

    trans_sort (str): key on which to bundle open beam transmission files within output lists

    **Returns**

    sample_scatt (sans2d[]): Sample Scattering

    blocked_beam (sans2d[]): Blocked Beam

    empty_scatt (sans2d[]): Empty Cell Scattering

    sample_trans (sans2d[]): Sample Transmission

    empty_trans (sans2d[]): Empty Cell Transmission

    open_beam_absolute (sans2d[]): Open Beam Transmission used for absolute scaling calculations

    open_beam_trans (sans2d[]): Open Beam Transmission used for transmission calculations

    | 2026-12-15 Jeff Krzywon combined SuperLoadSANS and autosort
    """
    data = SuperLoadSANS(filelist, do_det_eff=do_det_eff, do_deadtime=do_deadtime, deadtime=deadtime,
                         do_mon_norm=do_mon_norm, do_atten_correct=do_atten_correct, mon0=mon0,
                         check_timestamps=check_timestamps)
    return autosort(data, subsort=subsort, add_scattering=add_scattering, trans_sort=trans_sort)


def single_configuration(
        sample_scatt, blocked_beam, empty_scatt, sample_trans, empty_trans, open_beam_absolute, open_beam_trans,
        filelist=None, view_step=11, view_output="Circular Averaged Data (Unmasked)", mask=None):
    """Single module to handle all data reduction for a single configuration in a single shot

    **Inputs**

    sample_scatt (sans2d[]): Sample Scattering from SuperLoadAndSortSANS

    blocked_beam (sans2d[]): Blocked Beam from SuperLoadAndSortSANS

    empty_scatt (sans2d[]): Empty Cell Scattering from SuperLoadAndSortSANS

    sample_trans (sans2d[]): Sample Transmission from SuperLoadAndSortSANS

    empty_trans (sans2d[]): Empty Cell Transmission from SuperLoadAndSortSANS

    open_beam_absolute (sans2d[]): Open Beam Transmission used for absolute scaling calculations from SuperLoadAndSortSANS

    open_beam_trans (sans2d[]): Open Beam Transmission used for transmission calculations from SuperLoadAndSortSANS

    filelist (fileinfo[]): Detector sensitivity (DIV) and mask files used to reduce the data at this configuration.

    view_step {Reduction step} (int): Walk through each step of the reduction process to see the progress. A future update will remove this in favor
        of a final report showing the entire reduction process. Currently, there steps 0 through 11 are available.

    view_output {Display} (opt:Transmission Values|Absolute Scaling of 2D Data|2D Q Space|Circular Averaged Data (Unmasked)|Circular Averaged Data (Masked)|Other):
        What data would you like displayed?

    mask {The number of points to remove from the data} (range:x): Enter the number of points to trim from each end of the data.
        e.g. 0 and 1 will take a single point from the high-q region of the reduced data. Defaults to the entire range

    **Returns**

    output(sans1d[]): The data selected in the Display combo box.

    | 2026-04-24 Jeff Krzywon initial implementation
    | 2026-05-28 Jeff Krzywon API changes
    | 2026-10-20 Jeff Krzywon match IGOR: monitor normalization, attenuation, detector efficiency and large-angle T
    | 2026-12-15 Jeff Krzywon loading and sorting moved to SuperLoadAndSortSANS; sorted data are now inputs
    """
    template_def = {
        "name": "loader_template",
        "description": "SANS compact reduction",
        "modules":
        [
            {"x": 200, "y": 5, "title": "BB Subtract from Sample", "module": "ncnr.sans.subtract"},
            {"x": 200, "y": 65, "title": "BB Subtract from Empty Cell", "module": "ncnr.sans.subtract"},
            {"x": 200, "y": 155, "title": "Empty Transmission", "module": "ncnr.sans.generate_transmission",
                "config": {"auto_integrate": True, "align_by": "run.configuration"}
            },
            {"x": 685, "y": 95, "title": "Transmission Values", "module": "ncnr.sans.generate_transmission",
                "config": {"auto_integrate": True, "align_by": "run.configuration"}
            },
            {"x": 365, "y": 35, "title": "Scale by Transmission", "module": "ncnr.sans.product",},
            {"x": 525, "y": 5, "title": "Subtract Empty Cell from Sample", "module": "ncnr.sans.subtract"},
            {"x": 525, "y": 65, "title": "Load DIV", "module": "ncnr.sans.LoadDIV",
                "config": {"filelist": [{
                    "path": "ncnrdata/ancillary/ng7sans/DIV/PLEX_20190719_NG7.DIV", "source": "ncnr",
                    "mtime": 1564154809, "entries": ["entry"]}]},
            },
            {"x": 685, "y": 5, "title": "DIV Correction", "module": "ncnr.sans.correct_detector_sensitivity"},
            {"x": 895, "y": 35, "title": "Absolute Scaling of 2D Data", "module": "ncnr.sans.absolute_scaling",
                "config": {"auto_box": True}
            },
            {"x": 1045, "y": 35, "title": "2D Q Space", "module": "ncnr.sans.PixelsToQ",
                "config": {"correct_solid_angle": True}
            },
            {"x": 1190, "y": 35, "title": "Circular Averaged Data (Unmasked)", "module": "ncnr.sans.circular_av_new",
                "config": {"dQ_method": "IGOR", "bin_method": "IGOR"}
            },
            {"x": 1375, "y": 35, "title": "Circular Averaged Data (Masked)", "module": "ncnr.sans.mask_1d_data", "text_width": 93,
                "config": {"mask_indices": [mask]}
            },
            {"x": 200, "y": 245, "title": "Empty Cell Transmission", "module": "ncnr.sans.generate_transmission",
                "config": {"auto_integrate": True, "align_by": "run.configuration"}
            },
            {"x": 100, "y": 5, "title": "Large Angle Trans. Sample", "module": "ncnr.sans.correct_large_angle_transmission"},
            {"x": 100, "y": 65, "title": "Large Angle Trans. Empty Cell", "module": "ncnr.sans.correct_large_angle_transmission"},
        ],
        "wires":
        [
            # IGOR applies the large-angle transmission correction to SAM and EMP
            # (with their own transmissions), but not to BGD, before subtracting
            {"source": [0, "output"], "target": [5, "subtrahend"]},
            {"source": [1, "output"], "target": [4, "data"]},
            {"source": [2, "output"], "target": [4, "factor_param"]},
            {"source": [3, "output"], "target": [8, "Tsam"]},
            {"source": [3, "output"], "target": [13, "trans"]},
            {"source": [4, "output"], "target": [5, "minuend"]},
            {"source": [5, "output"], "target": [7, "sansdata"]},
            {"source": [6, "output"], "target": [7, "sensitivity"]},
            {"source": [6, "output"], "target": [8, "div"]},
            {"source": [7, "output"], "target": [8, "sample"]},
            {"source": [8, "output"], "target": [9, "data"]},
            {"source": [9, "output"], "target": [10, "data_sets"]},
            {"source": [10, "output"], "target": [11, "data"]},
            {"source": [12, "output"], "target": [14, "trans"]},
            {"source": [13, "output"], "target": [0, "subtrahend"]},
            {"source": [14, "output"], "target": [1, "subtrahend"]},
        ],
        "instrument": "ncnr.sans",
        "version": "1.0"
    }

    template = Template(**template_def)

    filelist = filelist or []
    div_files = [f for f in filelist if
                 re.search("((DIV|div)(.(h5|hdf5|hdf))?)$", f['path']) is not None]
    mask_files = [f for f in filelist if
                  re.search("((MASK|mask)(.(h5|hdf5|hdf))?)$", f['path']) is not None]

    # Create a singular mask using all mask files available
    mask_data = load_masks(mask_files)
    if len(mask_data):
        mask_array = np.zeros_like(mask_data[0].data.q, dtype=bool)
        for mask_i in mask_data:
            mask_array = np.logical_or(mask_array, mask_i.data)
    else:
        mask_array = None

    config = {"6": {"filelist": div_files}, "9": {"mask": mask_array}}

    # Sorted data are supplied directly to the unwired input terminals of the template nodes, by node number
    external_inputs = {
        "0": {"minuend": blocked_beam},
        "1": {"minuend": blocked_beam},
        "2": {"in_beam": sample_trans, "empty_beam": empty_trans},
        "3": {"in_beam": sample_trans, "empty_beam": open_beam_trans},
        "8": {"empty": open_beam_absolute},
        "12": {"in_beam": empty_trans, "empty_beam": open_beam_trans},
        "13": {"sansdata": sample_scatt},
        "14": {"sansdata": empty_scatt},
    }
    terminal_id = "output"

    output_lookup_table = {value.get("title", "None"):i for i, value in enumerate(template_def.get('modules', [{}]))}

    match view_output:
        case "Other":
            try:
                view_step = int(view_step)
            except ValueError:
                view_step = 0
        case _:
            view_step = output_lookup_table[view_output]

    target = (view_step, terminal_id) if view_step >= 0 else (None, None)
    results = process_template(template, config, target=target, external_inputs=external_inputs)
    data_list = results.values
    return data_list


@module
def scale_to_data(data_to_scale: SansIQData | Sans1dData, data_to_scale_by: SansIQData | Sans1dData) -> SansIQData | Sans1dData:
    """Scale a data set relative to another data set.

    **Inputs**

    data_to_scale (sans1d): SANS 1D to be scaled

    data_to_scale_by (sans1d): SANS 1D the data set should be scaled to

    **Returns**

    output(sans1d): A scaled 1D SANS data set

    | 2025-07-30 Jeff Krzywon initial implementation
    """
    scaling_factor = 1.0
    if data_to_scale_by is not None:
        scaling_factor = get_scaling_factor_between_data(data_to_scale, data_to_scale_by)
    new_data = rescale_1d(data_to_scale, scaling_factor)
    return new_data


@module
def scale_by_factor(data_to_scale: SansIQData | Sans1dData, scaling_factor: float = 1.0) -> SansIQData | Sans1dData:
    """Scale a data set relative to another data set.

    **Inputs**

    data_to_scale (sans1d): SANS 1D to be scaled

    scaling_factor (float): The factor to scale a dataset by

    **Returns**

    output(sans1d): A scaled 1D SANS data set

    | 2025-07-30 Jeff Krzywon initial implementation
    """
    new_data = rescale_1d(data_to_scale, scaling_factor)
    return new_data


@module
def shift_to_data(data_to_shift: SansIQData | Sans1dData, data_to_shift_to: SansIQData | Sans1dData) -> SansIQData | Sans1dData:
    """Scale a data set relative to another data set.

    WARNING: This is, in general, a bad idea. Data should never be scaled, and this is not included in the default
             protocol. Use at your own risk.

    **Inputs**

    data_to_shift (sans1d): SANS 1D where the intensity is to be shifted by a fixed amount on all Q values

    data_to_shift_to (sans1d): SANS 1D the data set should be shifted to match

    **Returns**

    output(sans1d): A 1D SANS data set that has been shifted

    | 2025-08-05 Jeff Krzywon initial implementation
    """
    shifting_factor = 0.0
    if data_to_shift_to is not None:
        shifting_factor = get_shifting_factor_between_data(data_to_shift, data_to_shift_to)
    new_data = shift_1d(data_to_shift, shifting_factor)
    return new_data


@module
def shift_by_factor(data_to_shift: SansIQData | Sans1dData, shifting_factor: float = 0.0) -> SansIQData | Sans1dData:
    """Scale a data set relative to another data set.

    **Inputs**

    data_to_shift (sans1d): SANS 1D to be scaled

    shifting_factor (float): The factor to scale a dataset by

    **Returns**

    output(sans1d): A scaled 1D SANS data set

    | 2025-08-05 Jeff Krzywon initial implementation
    """
    new_data = shift_1d(data_to_shift, shifting_factor)
    return new_data


@module
def mask_1d_data(data: list[SansIQData | Sans1dData],
                 mask_indices: list[list[int]] | list[int] | None = None) -> list[SansIQData | Sans1dData]:
    """
    Identify and mask out user-specified points.

    This defines the *mask* attribute of *data* to include all data
    except those indicated in *mask_indices*.  Any previous mask is cleared.
    The masked data are not actually removed from the data, since this
    operation is done by *join*.

    **Inputs**

    data (sans1d[]) : background data which may contain specular point

    mask_indices (index[]*) : 0-origin data point indices to mask. For example,
    *mask_indices=[1,4,6]* masks the 2nd, 5th and 7th point respectively. Each
    dataset should have its own mask.

    **Returns**

    output (sans1d[]) : masked data

    | 2025-08-01 Jeff Krzywon: initial port of refl mask_points
    """
    returns = []
    if not mask_indices:
        # Return early if no masking is to occur
        return data
    if isinstance(mask_indices[0], int):
        # If a bare list of indices is sent, make into a list of lists
        mask_indices = [mask_indices]
    if len(mask_indices) == 1 and isinstance(mask_indices[0], list):
        # If only a single list of indices is sent, assume it should be applied to all data
        mask_indices = mask_indices * len(data)
    for dataset, mask in zip(data, mask_indices):
        data_set = copy(dataset)
        data_set.q_slice = [mask[0] - 1 if mask[0] else 1, 0 - mask[1] if mask[1] else -1]
        returns.append(data_set.masked())
    return returns


@module
def sort_n_data_sets(data: list[SansIQData], align_by: str | None = None) -> list[SansIQData]:
    """A module that allows the user to combine multiple reduced 1D data sets together. This is a similar process to the
    NSORT function in the Igor Pro macros. This will optionally scale each data set by a defined amount and then exclude
    a number of points from each end of the data set. The primary reason for performing this task is to combine multiple
    instrument configurations together that were measured at the same sample condition.

    :param data: A list of reduced data sets that will be combined.
    :return: A single data set with all the other data sets scaled, and q cutoff points removed.

    **Inputs**

    data (sans1d[]): SANS 1D data reduced data

    align_by (str): for multiple inputs, multiply data that matches factor_param with this metadata value

    **Returns**

    output (sans1d[]): A combined reduced data set with all points stitched together into a single data object

    | 2025-07-29 Jeff Krzywon initial implementation
    """
    # Create a data object, so we aren't modifying the underlying data that will be displayed
    if not align_by:
        align_by = 'sample.GroupID,'
    sorted_data = {}
    # Sort data by alignment (usually data ID, but other times, this could be temperature, pressure, etc.)
    for datum in data:
        # Get data with the q points cutoff
        key = get_compound_key(datum.metadata, align_by)
        cutoff = datum.masked()
        # Scale the intensity by the scaling factor
        if hasattr(datum, 'scaling_factor'):
            new_data = rescale_1d(cutoff, datum.scaling_factor)
        else:
            new_data = cutoff
        if key not in sorted_data.keys():
            sorted_data[key] = SansIQData(np.zeros(0), np.zeros(0), np.zeros(0), np.zeros(0), np.zeros(0), np.zeros(0))
        sorted_data[key].append_1d_data_set(new_data)
        sorted_data[key].append_metadata(datum.metadata)
    return list(sorted_data.values())


def view_metadata(data) -> list:
    """View the file metadata dictionary.

    **Inputs**

    data (sans1d[]): SANS data with metadata

    **Returns**

    output (params[]): A list of the metadata dictionaries

    | 2026-07-21 Jeff Krzywon initial implementation
    """
    if not isinstance(data, list):
        data = [data]

    return [Parameters(sanitize_metadata(data_set.metadata)) for data_set in data if data_set is not None]
