import itertools
from collections import OrderedDict
from io import BytesIO
from posixpath import basename

import numpy as np

from reductus.dataflow.lib.uncertainty import Uncertainty
from reductus.dataflow.lib import uncertainty

from .sansdata import SansData


#################
# Loader stuff
#################

def is_hdf5(fid):
    """Return True if the file object holds an HDF5 (NeXus) file, or a zipped one."""
    head = fid.read(8)
    fid.seek(0)
    return head.startswith(b"\x89HDF") or head.startswith(b"PK")


def load_masks(filelist):
    """
    Load detector mask files (VAX format *.MASK or NeXus HDF5) into SansData objects.

    The mask is stored as the data (1 for masked pixels, 0 otherwise) so that it
    can be listed and viewed like any other 2D detector data set.
    """
    from reductus.dataflow.fetch import url_get
    from .sans_vaxformat import readMask
    from .loader import _read_nexus_sensitivity

    output = []
    for fileinfo in filelist or []:
        name = basename(fileinfo['path'])
        fid = BytesIO(url_get(fileinfo, mtime_check=False))
        if is_hdf5(fid):
            # same layout as the NeXus sensitivity files: the detector data of the first entry
            mask = _read_nexus_sensitivity(name, fid)
        else:
            mask = readMask(fid)
        mask = np.asarray(mask, dtype="float64")
        metadata = OrderedDict([
            ("run.filename", name),
            ("analysis.groupid", -1),
            ("analysis.intent", "MASK"),
            ("analysis.filepurpose", "Mask"),
            ("run.experimentScanID", name),
            ("sample.description", "MASK"),
            ("sample.name", name),
            ("entry", "entry"),
            ("sample.labl", "MASK"),
            ("run.configuration", "MASK"),
        ])
        output.append(SansData(data=Uncertainty(mask, np.zeros_like(mask)), metadata=metadata))
    return output


def is_calibration_hdf5(fid, name, label, markers):
    """
    Return True if the file object is a NeXus (HDF5) calibration file of one kind.

    NeXus DIV and MASK files have no distinguishing extension, so check for
    ``label`` in the file name, then for any of ``markers`` in the descriptive
    text stored in the file (e.g. "Sensitivity (DIV) created ...").
    """
    if not is_hdf5(fid):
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


def is_div_hdf5(fid, name=""):
    """Return True if the file object is a NeXus (HDF5) detector sensitivity file."""
    return is_calibration_hdf5(fid, name, "DIV", ("(DIV)", "Sensitivity"))


def is_mask_hdf5(fid, name=""):
    """Return True if the file object is a NeXus (HDF5) detector mask file."""
    return is_calibration_hdf5(fid, name, "MASK", ("MASK file", "(MASK)"))


def is_mask_file(fid, name=""):
    """Return True for a VAX format (*.MASK) or NeXus (HDF5) detector mask file."""
    return name.upper().endswith(".MASK") or is_mask_hdf5(fid, name)


def to_sansdata(rawdata, flip=False, transpose=False):
    areaDetector = rawdata.detectors['detector']['data']['value']
    shape = areaDetector.shape
    if len(shape) < 2 or len(shape) > 3:
        raise ValueError("areaDetector data must have dimension 2 or 3")
        return
    if len(shape) == 2:
        # add another dimension at the front
        shape = (1,) + shape
        areaDetector = areaDetector.reshape(shape)
    datasets = []
    for i in range(shape[0]):
        subset = areaDetector[i].copy()
        if flip:
            subset = subset[:, ::-1]
        if transpose:
            subset = subset.T
        datasets.append(SansData(data=subset, metadata=rawdata.metadata))
    return datasets


def get_compound_key(data_dict, compound_key, separator=","):
    subkeys = [s.strip() for s in compound_key.split(separator)]
    key = separator.join([str(data_dict.get(sk, 'unknown')) for sk in subkeys])
    return key


def beam_relative_coordinates(sansdata):
    """
    Pixel-center positions (cm) relative to the beam center, including the
    IGOR non-linear (tan) detector correction, plus the sample-detector distance.
    Same geometry as IGOR DetCorr: xd = dc_fx(i) - dc_fx(x0).
    """
    Z = sansdata.metadata["det.dis"] + sansdata.metadata["sample.position"]
    shape = sansdata.data.x.shape
    x0 = sansdata.metadata['det.beamx']
    y0 = sansdata.metadata['det.beamy']
    xcenter, ycenter = [(dd + 1.0 ) /2.0 for dd in shape]
    x, y = np.indices(shape) + 1.0
    sx = sansdata.metadata['det.pixelsizex']
    sy = sansdata.metadata['det.pixelsizey']
    sx3 = sy3 = 1000.0 # cm
    X = sx3 * np.tan((x - xcenter) *sx / sx3) - sx3 * np.tan((x0 - xcenter) * sx / sx3)
    Y = sy3 * np.tan((y - ycenter) *sy / sy3) - sy3 * np.tan((y0 - ycenter) * sy / sy3)
    return X, Y, Z


def pair_data_with_params(data, factor_param, align_by="none"):
    """
    Broadcast/align a list of datasets with a list of parameter sets,
    following the same rules as :func:`product`.  Returns a list of
    (data, params) tuples; params is None when no factor is given.
    """
    if not factor_param:
        return [(d, None) for d in data]
    if len(factor_param) == 1:
        factor_param = factor_param * len(data)
    elif len(data) == 1:
        data = data * len(factor_param)
    if align_by.lower() != "none":
        lookup = dict([(get_compound_key(f.params, align_by), f) for f in factor_param])
        return [(d, lookup.get(get_compound_key(d.metadata, align_by), None)) for d in data]
    # never drop data when the lists differ in length; unmatched data are left uncorrected
    return [(d, f) for d, f in itertools.zip_longest(data, factor_param[:len(data)]) if d is not None]


def getPoissonUncertainty(y):
    """ for a poisson-distributed observable, get the range of
     expected actual values for a particular measured value.
     As described in the documentation for the error analysis
     on the BaBar experiment:

    4)      An alternative with some nice properties is +-0.5 + sqrt(n+0.25)
    i.e upper error = 0.5 + sqrt(n+0.25), lower error = -0.5 + sqrt(n+0.25).
    These produce the following intervals:
    n    low      high     cred.
    0 0.000000  1.000000 0.632121
    1 0.381966  2.618034 0.679295
    2 1.000000  4.000000 0.681595
    3 1.697224  5.302776 0.682159
    4 2.438447  6.561553 0.682378
    5 3.208712  7.791288 0.682485
    6 4.000000  9.000000 0.682545
    7 4.807418 10.192582 0.682582
    8 5.627719 11.372281 0.682607
    9 6.458619 12.541381 0.682624
    """
    hi = 0.5 + np.sqrt(y + 0.25)
    lo = -0.5 + np.sqrt(y + 0.25)
    # return {"yupper": y+hi, "ylower": y-lo, "hi": hi, "lo": lo}
    return {"yupper": y + hi, "ylower": y - lo}


def get_index(t, x):
    if (x == "" or x == None):
        return None
    if float(x) > t.max():
        return None
    if float(x) < t.min():
        return None
    tord = np.argsort(t)
    return tord[np.searchsorted(t, float(x), sorter=tord)]


def sumBox(data, xmin, xmax, ymin, ymax):
    res = data.copy()
    if data.qx is None or data.qy is None:
        # then use pixels
        xslice = slice(int(np.ceil(xmin)) if xmin is not None else None,
                       int(np.floor(xmax)) if xmax is not None else None)
        yslice = slice(int(np.ceil(ymin)) if ymin is not None else None,
                       int(np.floor(ymax)) if ymax is not None else None)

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

    dataslice = (xslice, yslice)
    box_sum = uncertainty.sum(data.data[dataslice])
    return box_sum


def oversample_2d(input_array, oversampling):
    return np.repeat(np.repeat(input_array, oversampling, 0), oversampling, 1)


def circular_average_igor(data, mask, bin_width=1):
    """
    Direct port of CircularAverageTo1D() / IncrementPixel() from IGOR
    CircSectAve.ipf (circular average only).

    Annuli are uniform in real-space radius on the detector (width
    bin_width * pixel size), not uniform in Q.  Pixels within rcentr = 100 mm
    of the beam center are split into 3x3 sub-pixels, all others are kept
    whole.  Errors are the standard error of the mean of the pixel values in
    each annulus, as in IGOR.

    Returns Q, I, sigma_I, ncells, ddr (bin width in cm) and the per-sub-pixel
    (bin index, weight, pixel index) used, so other pixel quantities can be
    averaged in the same way.
    """
    sx = data.metadata['det.pixelsizex']  # cm
    sy = data.metadata['det.pixelsizey']  # cm
    ddr = bin_width * sx  # annulus width (cm)
    rcentr = 10.0  # 100 mm, in cm
    dtdist = data.Z  # sample-detector distance (cm)
    wavelength = data.metadata['resolution.lmda']

    # beam-center-relative pixel positions (non-linear corrected), cm
    dx = data.X
    dy = data.Y
    pix = data.data.x
    npix = pix.size
    pixel_index = np.arange(npix).reshape(pix.shape)

    use = mask.astype(bool)
    r_pix = np.sqrt(dx ** 2 + dy ** 2)
    whole = use & (r_pix > rcentr)
    split = use & (r_pix <= rcentr)

    # whole pixels: weight 1
    r_list = [r_pix[whole]]
    w_list = [np.ones(np.count_nonzero(whole))]
    p_list = [pixel_index[whole]]
    # split pixels: 3x3 sub-pixels at offsets (ll - 2)*s/3, weight 1/9
    for ll in (-1, 0, 1):
        for kk in (-1, 0, 1):
            dxx = dx[split] + ll * sx / 3.0
            dyy = dy[split] + kk * sy / 3.0
            r_list.append(np.sqrt(dxx ** 2 + dyy ** 2))
    p_list.extend([pixel_index[split]] * 9)
    w_list.extend([np.full_like(p_list[-1], 1.0 / 9.0)] * 9)
    r_sub = np.concatenate(r_list)
    w_sub = np.concatenate(w_list)
    p_sub = np.concatenate(p_list)

    # ir = trunc(r/ddr) + 1 in IGOR (1-based); 0-based bin index here
    bins = np.trunc(r_sub / ddr).astype(int)
    nq = bins.max() + 1 if bins.size else 0

    vals = pix.ravel()[p_sub]
    aveint = np.bincount(bins, weights=vals * w_sub, minlength=nq)
    dsq = np.bincount(bins, weights=vals * vals * w_sub, minlength=nq)
    ncells = np.bincount(bins, weights=w_sub, minlength=nq)

    large_num = 1.0
    I = np.zeros(nq)
    sigave = np.full(nq, large_num)
    has = ncells > 0
    I[has] = aveint[has] / ncells[has]
    many = ncells > 1
    var = np.zeros(nq)
    var[many] = dsq[many] / ncells[many] - I[many] ** 2
    good = many & (var > 0)
    sigave[good] = np.sqrt(var[good] / (ncells[good] - 1))

    kk = np.arange(1, nq + 1)
    rr = (2 * kk - 1) * ddr / 2.0
    theta = 0.5 * np.arctan(rr / dtdist)
    Q = (4 * np.pi / wavelength) * np.sin(theta)

    return Q, I, sigave, ncells, ddr, (bins, w_sub, p_sub)


def circular_average_oversampled(data, mask, q_min=None, q_max=None, q_step=None, dQ_method='none'):
    """ Original reductus circular average: constant-width Q bins, 3x3 oversampling of every pixel """
    if q_step is None:
        q_step = data.qx[1, 0] - data.qx[0, 0] / 1.0

    if q_min is None:
        q_min = q_step

    if q_max is None:
        q_max = data.q[mask].max()

    q_bins = np.arange(q_min, q_max + q_step, q_step)
    Q = (q_bins[:-1] + q_bins[1:]) / 2.0

    oversampling = 3

    o_mask = oversample_2d(mask, oversampling)
    o_qxi, o_qyi = np.indices(o_mask.shape)
    o_qx_offsets = ((o_qxi % oversampling) + 0.5) / oversampling
    o_qy_offsets = ((o_qyi % oversampling) + 0.5) / oversampling
    qx_width = oversample_2d(data.qx_high - data.qx_low, oversampling)
    qy_width = oversample_2d(data.qy_high - data.qy_low, oversampling)
    original_lookups = (np.floor_divide(o_qxi, oversampling), np.floor_divide(o_qyi, oversampling))
    o_qx = data.qx_low[original_lookups] + (qx_width * o_qx_offsets)
    o_qy = data.qy_low[original_lookups] + (qy_width * o_qy_offsets)
    o_qz = oversample_2d(data.qz, oversampling)
    o_q = np.sqrt(o_qx ** 2 + o_qy ** 2 + o_qz ** 2)
    o_data = oversample_2d(data.data, oversampling)  # Uncertainty object...
    o_meanQ = oversample_2d(data.meanQ, oversampling)
    o_shadow_factor = oversample_2d(data.shadow_factor, oversampling)
    o_dq_para = oversample_2d(data.dq_para, oversampling)
    o_pixel = oversample_2d(np.arange(data.data.x.size).reshape(data.data.x.shape), oversampling)

    I, _bins_used = np.histogram(o_q[o_mask], bins=q_bins, weights=o_data.x[o_mask])
    I_norm, _ = np.histogram(o_q[o_mask], bins=q_bins, weights=np.ones_like(o_data.x[o_mask]))
    Q_mean, _ = np.histogram(o_q[o_mask], bins=q_bins, weights=o_meanQ[o_mask])
    ShadowFactor, _ = np.histogram(o_q[o_mask], bins=q_bins, weights=o_shadow_factor[o_mask])

    # Variance: the sub-pixels of one pixel are fully correlated, so each pixel
    # contributes (number of its sub-pixels in the bin)^2 * variance, not
    # (number of sub-pixels) * variance (which underestimated the variance by
    # up to oversampling**2).
    nbins = len(Q)
    in_range = (o_q[o_mask] >= q_bins[0]) & (o_q[o_mask] <= q_bins[-1])
    b = np.clip(np.digitize(o_q[o_mask][in_range], q_bins) - 1, 0, nbins - 1)
    p = o_pixel[o_mask][in_range]
    npix = data.data.x.size
    pairs, counts = np.unique(b.astype(np.int64) * npix + p, return_counts=True)
    I_var = np.bincount(pairs // npix, weights=(counts.astype(float) ** 2) * data.data.variance.ravel()[pairs % npix],
                        minlength=nbins)

    nonzero_mask = I_norm > 0

    I[nonzero_mask] /= I_norm[nonzero_mask]
    I_var[nonzero_mask] /= (I_norm[nonzero_mask] ** 2)
    Q_mean[nonzero_mask] /= I_norm[nonzero_mask]
    ShadowFactor[nonzero_mask] /= I_norm[nonzero_mask]

    if dQ_method == 'IGOR':
        Q_mean, Q_mean_error, ShadowFactor = calculateDQ_IGOR(data, Q)
    elif dQ_method == 'statistical':
        # exclude Q_mean_lookups that overflow the length of the calculated Q_mean:
        Q_lookup = np.digitize(o_q[o_mask], bins=q_bins)
        Q_lookup_mask = (Q_lookup < len(Q))
        Q_mean_center = Q_mean[Q_lookup[Q_lookup_mask]]
        Q_var_contrib = (o_meanQ[o_mask][Q_lookup_mask] - Q_mean_center) ** 2 + (o_dq_para[o_mask][Q_lookup_mask]) ** 2
        Q_var, _ = np.histogram(o_meanQ[o_mask][Q_lookup_mask], bins=q_bins, weights=Q_var_contrib)
        Q_var[nonzero_mask] /= I_norm[nonzero_mask]
        Q_mean_error = np.sqrt(Q_var)
    else:
        # 'none' is the default
        Q_mean_error = np.zeros_like(Q)

    return Q, I, I_var, Q_mean, Q_mean_error, ShadowFactor


def moments(data):
    """Returns (height, x, y, width_x, width_y)
    the gaussian parameters of a 2D distribution by calculating its
    moments """
    total = data.sum()
    X, Y = np.indices(data.shape)
    x = (X * data).sum() / total
    y = (Y * data).sum() / total
    col = data[:, int(round(y))]
    width_x = np.sqrt(np.abs((np.arange(col.size) - x) ** 2 * col).sum() / col.sum())
    row = data[int(round(x)), :]
    width_y = np.sqrt(np.abs((np.arange(row.size) - y) ** 2 * row).sum() / row.sum())
    height = data.max()
    return height, x, y, width_x, width_y


def correct_solid_angle(sansdata):
    """
    Given a SansData with q, qx, qy, and theta images defined,
    correct for the fact that the detector is flat and the Ewald sphere
    is curved. Need to calculate theta first, so do PixelsToQ before this.

    **Inputs**

    data (sans2d): data in

    **Returns**

    output (sans2d): corrected for mapping to Ewald

    2016-08-03 Brian Maranville
    """

    sansdata.data.x = sansdata.data.x * (np.cos(sansdata.theta) ** 3)
    return sansdata


def lookup_attenuation(instrument_name, attenNo, wavelength, tables=None):
    if attenNo == 0:
        return {"att": 1.0, "att_err": 0.0}

    if tables is not None:
        ai = tables
    else:
        from .attenuation_constants import attenuation
        ai = attenuation[instrument_name]
    attenNoStr = format(int(attenNo), 'd')
    att = ai['att'][attenNoStr]
    att_err = ai['att_err'][attenNoStr]
    wavelength_key = ai['lambda']

    wmin = np.min(wavelength_key)
    wmax = np.max(wavelength_key)
    if wavelength < wmin or wavelength > wmax:
        raise ValueError(
            "Wavelength out of calibration range (%f, %f). You must manually enter the absolute parameters" % (wmin,
                                                                                                               wmax))

    w = np.array([wavelength], dtype="float")
    att_interp = np.interp(w, wavelength_key, att, 1.0, np.nan)
    att_err_interp = np.interp(w, wavelength_key, att_err)
    return {"att": att_interp[0], "att_err": att_err_interp[0]}  # err here is percent error


def attenuation_factor(data, instrument="NG7"):
    """
    Attenuation factor (as an Uncertainty) for a dataset, using the tables
    stored in the data file when present, otherwise the built-in tables for
    the instrument named in the file (falling back to *instrument*).
    """
    # Default to use the instrument name from the file, rather that the name passed by the method.
    instrument = data.metadata.get('instrument.name', instrument) or instrument
    instrument = str(instrument).split(":")[-1]
    attenNo = int(round(float(data.metadata['run.atten'])))
    wavelength = data.metadata['resolution.lmda']
    atten_tables = data.metadata.get('run.atten_factors', None)
    atten_error_tables = data.metadata.get('run.atten_factor_errors', None)
    full_table = None
    if atten_tables is not None and atten_error_tables is not None:
        wavelengths = []
        attens = []
        atten_errors = []
        for atten_row, error_row in zip(atten_tables, atten_error_tables):
            try:
                float(atten_row[0])
            except (ValueError, TypeError):
                # Empty or alpha-numeric rows should be skipped
                continue
            # The first item is the wavelength
            wavelengths.append(float(atten_row[0]))
            # The rest of the items are the factors for attenuator 0, 1, 2, ...
            attens.append([float(x) for x in atten_row[1:]])
            atten_errors.append([float(x) for x in error_row[1:]])
        if wavelengths:
            # lookup_attenuation expects {attenNo string: column vs. wavelength}
            # (previously the row-major list was indexed by a string, which fails
            # for any attenuator other than 0)
            attens = np.asarray(attens, dtype=float)
            atten_errors = np.asarray(atten_errors, dtype=float)
            full_table = {
                'lambda': np.asarray(wavelengths, dtype=float),
                'att': dict((str(i), attens[:, i]) for i in range(attens.shape[1])),
                'att_err': dict((str(i), atten_errors[:, i]) for i in range(atten_errors.shape[1])),
            }
    attenuation = lookup_attenuation(instrument, attenNo, wavelength, full_table)
    att = attenuation['att']
    percent_err = attenuation['att_err']
    att_variance = (att * percent_err / 100.0) ** 2
    return Uncertainty(att, att_variance)


def sanitize_metadata(obj):
    """Recursively convert dictionary values into serializable Python primitives."""
    if isinstance(obj, dict):
        return {str(k): sanitize_metadata(v) for k, v in obj.items()}
    elif isinstance(obj, (list, tuple)):
        return [sanitize_metadata(v) for v in obj]
    elif isinstance(obj, np.ndarray):
        return obj.tolist()
    elif isinstance(obj, np.number):
        return obj.item()
    elif isinstance(obj, (str, int, float, bool, type(None))):
        return obj
    else:
        # Convert custom objects like SansData, datetime, etc. to strings
        return str(obj)


def _find_nearest(array: np.ndarray, value: float) -> float:
    """Find the value in an array closest to the seek value.

    :param array: A numpy array of numerical values any dimension.
    :param value: The value to compare to the array used to find the closest array value.
    :return: The array value closest to the seek value.
    """
    array = np.asarray(array)
    idx = (np.abs(array - value)).argmin()
    return array[idx]


def get_scaling_factor_between_data(scale_to_data: np.ndarray, data_to_be_scaled: np.ndarray) -> float:
    """Find the overlap region between two numerical arrays, and find the ratio of the sum of values in the overlap
    region.

    :param scale_to_data: A numerical array
    """

    if min(data_to_be_scaled) > min(scale_to_data):
        # Overlap is on the high-Q end of the data to be scaled
        scale_to_upper_index = np.where(scale_to_data == _find_nearest(scale_to_data, np.max(data_to_be_scaled)))[0]
        scaled_lower_index = np.where(data_to_be_scaled == _find_nearest(data_to_be_scaled, np.min(scale_to_data)))[0]
        numerator = np.sum(data_to_be_scaled[scaled_lower_index:])
        denominator = np.sum(scale_to_data[:scale_to_upper_index])
    else:
        # Overlap is on the low-Q end of the data to be scaled
        scaled_upper_index = np.where(scale_to_data == _find_nearest(scale_to_data, np.min(data_to_be_scaled)))[0]
        scale_to_lower_index = np.where(data_to_be_scaled == _find_nearest(data_to_be_scaled, np.max(scale_to_data)))[0]
        numerator = np.sum(data_to_be_scaled[:scaled_upper_index])
        denominator = np.sum(scale_to_data[scale_to_lower_index:])
    # Slice data at limits after determining if you slice the upper or lower section
    # Sum all values in the sliced section
    # Divide scale_to_data sum by data_to_be_scaled sum
    return numerator / denominator


def get_shifting_factor_between_data(scale_to_data: np.ndarray, data_to_be_scaled: np.ndarray) -> float:
    """Find the overlap region between two numerical arrays, and average difference between the regions

    :param scale_to_data: A numerical array
    """

    if min(data_to_be_scaled) > min(scale_to_data):
        # Overlap is on the high-Q end of the data to be scaled
        scale_to_upper_index = np.where(scale_to_data == _find_nearest(scale_to_data, np.max(data_to_be_scaled)))[0]
        scaled_lower_index = np.where(data_to_be_scaled == _find_nearest(data_to_be_scaled, np.min(scale_to_data)))[0]
        a = np.sum(data_to_be_scaled[scaled_lower_index:])
        b = np.sum(scale_to_data[:scale_to_upper_index])
        npts = len(data_to_be_scaled) - scaled_lower_index
    else:
        # Overlap is on the low-Q end of the data to be scaled
        scaled_upper_index = np.where(scale_to_data == _find_nearest(scale_to_data, np.min(data_to_be_scaled)))[0]
        scale_to_lower_index = np.where(data_to_be_scaled == _find_nearest(data_to_be_scaled, np.max(scale_to_data)))[0]
        a = np.sum(data_to_be_scaled[:scaled_upper_index])
        b = np.sum(scale_to_data[scale_to_lower_index:])
        npts = scaled_upper_index
    # Slice data at limits after determining if you slice the upper or lower section
    # Sum all values in the sliced section
    # Divide scale_to_data sum by data_to_be_scaled sum
    return (a - b) / npts


# @module
def draw_ellipse(data, ellipse=[0, 0, 0.01, 0.01]):
    """
    draw an ellipse on the data

    **Inputs**

    data (sans2d): data in

    ellipse (range:ellipse): ellipse to draw

    **Returns**

    output (sans2d): the same data

    2019-07-31  Brian Maranville
    """

    return data


# @cache
# @module
def calculateDQ(data):
    """
    Add the dQ column to the data, based on slit apertures and gravity
    r_dist is the real-space distance from ctr of detector to QxQy pixel location

    From `NCNR_Utils.ipf` (Steve R. Kline) in which the math is in turn from:

    | D.F.R Mildner, J.G. Barker & S.R. Kline J. Appl. Cryst. (2011). 44, 1127-1129.
    | *The effect of gravity on the resolution of small-angle neutron diffraction peaks*
    | [ doi:10.1107/S0021889811033322 ]

    **Inputs**

    data (sans2d): data in

    **Returns**

    output (sans2d): data in with dQ column filled in

    2017-06-16  Brian Maranville
    """

    G = 981.  # !    ACCELERATION OF GRAVITY, CM/SEC^2
    acc = vz_1 = 3.956e5  # velocity [cm/s] of 1 A neutron
    m_h = 252.8  # m/h [=] s/cm^2
    # the detector pixel is square, so correct for phi
    DDetX = data.metadata["det.pixelsizex"]
    DDetY = data.metadata["det.pixelsizey"]
    xctr = data.metadata["det.beamx"]
    yctr = data.metadata["det.beamy"]

    shape = data.data.x.shape
    x, y = np.indices(shape) + 1.0  # detector indexing starts at 1...
    X = DDetX * (x - xctr)
    Y = DDetY * (y - yctr)

    sampleOff = data.metadata["sample.position"]
    apOff = data.metadata["resolution.ap2Off"]
    S1 = data.metadata["resolution.ap1"] / 2.0  # use radius
    S2 = data.metadata["resolution.ap2"] / 2.0  # use radius
    L1 = data.metadata["resolution.ap12dis"]
    L2 = data.metadata["det.dis"] + sampleOff + apOff
    LP = 1.0 / (1.0 / L1 + 1.0 / L2)
    SDD = L2
    SSD = L1
    lambda0 = data.metadata["resolution.lmda"]  # 15
    DL_L = data.metadata["resolution.dlmda"]  # 0.236
    YG_d = -0.5 * G * SDD * (SSD + SDD) * (lambda0 / acc) ** 2
    kap = 2.0 * np.pi / lambda0
    phi = np.mod(np.arctan2(Y + 2.0 * YG_d, X), 2.0 * np.pi)  # from x-axis, from 0 to 2PI
    proj_DDet = np.abs(DDetX * np.cos(phi)) + np.abs(DDetY * np.sin(phi))
    r_dist = np.sqrt(X ** 2 + (Y + 2.0 * YG_d) ** 2)  # radial distance from ctr to pt

    sig_perp = kap * kap / 12.0 * (3.0 * (S1 / L1) ** 2 + 3.0 * (S2 / LP) ** 2 + (proj_DDet / L2) ** 2)
    sig_perp = np.sqrt(sig_perp)

    a_val = 0.5 * G * SDD * (SSD + SDD) * m_h ** 2 * 1e-16  # units now are cm /(A^2)

    var_QL = 1.0 / 6.0 * ((kap / SDD) ** 2) * (DL_L ** 2) * (
                r_dist ** 2 - 4.0 * r_dist * a_val * (lambda0 ** 2) * np.sin(phi) + 4.0 * (a_val ** 2) * (lambda0 ** 4))
    sig_para_new = np.sqrt(sig_perp ** 2 + var_QL)

    data.dq_perp = sig_perp
    data.dq_para = sig_para_new
    return data


def calculateMeanQ(data):
    """ calculate the overlap of the beamstop with the pixel """
    from scipy.special import erf

    BS = data.metadata['det.bstop'] / 2.0  # diameter to radius, already in cm

    DDetX = data.metadata["det.pixelsizex"]
    DDetY = data.metadata["det.pixelsizey"]
    sampleOff = data.metadata["sample.position"]
    apOff = data.metadata["resolution.ap2Off"]
    wavelength = data.metadata['resolution.lmda']
    L1 = data.metadata["resolution.ap12dis"]
    L2 = data.metadata["det.dis"] + sampleOff + apOff
    LB = 20.1 + 1.61 * BS  # empirical formula from NCNR_Utils.ipf, line 123 in "getResolution"
    BS_prime = BS + (BS * LB / (L2 - LB))  # adding triangular shadow from LB to L2

    r0 = data.r
    r0_mean = r0.copy()
    # width of the resolution function, on average
    # could be corrected for phi if taking into account non-square pixels...
    v_d = ((DDetX + DDetY) / (2.0 * np.sqrt(np.log(256.0)))) ** 2

    # cutoff_weight ~ integral[-inf, r0-BS_prime]1/sqrt(2*pi*dq**2) * exp(-r**2 / (2*dq**2))
    #               = 0.5 * (1.0 + erf((r0 - BS_prime)/(2.0 * dq)))
    shadow_factor = 0.5 * (1.0 + erf((r0 - BS_prime) / np.sqrt(2.0 * v_d)))
    shadow_factor[shadow_factor < 1e-16] = 1e-16

    # inside_mask = (r0 <= BS_prime)
    # outside_mask = np.logical_not(inside_mask)
    # inside the beamstop, the center of mass of the distribution is displaced by
    # the center of the cutoff tail (relative to r0) on the high side, approx.
    # cutoff_weighted_integral ~ integral[BS_prime - r0, inf] 1/sqrt(2*pi*dq**2) * r * exp(-r**2 / (2*dq**2))
    #               = 1.0/sqrt(2*pi*dq**2) * 1.0/dq**2 * exp(-(BS_prime - r0)**2 / (2 * dq**2))
    #
    # then new_center = r0 + cutoff_weighted_integral / cutoff_integral
    # but the cutoff_integral = shadow_factor, so :
    #
    # cutoff_weighted_integral_inside = 1.0/(np.sqrt(2.0 * np.pi) * dq[inside_mask]**3) * np.exp(-(BS_prime - r0[inside_mask])**2 / (2 * dq[inside_mask]**2))
    # cutoff_center_inside = cutoff_weighted_integral_inside / shadow_factor[inside_mask]
    # r0_mean[inside_mask] += cutoff_center_inside

    # outside the beamstop, the center of mass of the distribution is displaced by the center
    # of what is left after subtracting the cutoff tail, but the weighted sum of
    # cutoff_center * cutoff_integral + remainder_center * remainder_integral == 0!
    # (equivalent to saying cutoff_weighted_integral + remainder_weighted_integral = 0)
    # and also we know that cutoff_integral + remainder_integral = 1 (normalized gaussian)
    # cutoff_weighted_integral ~ integral[-inf, r0-BS_prime] 1/sqrt(2*pi*dq**2) r exp(-r**2 / (2*dq**2))
    #               = -1.0/sqrt(2*pi*dq**2) * 1.0/dq**2 * exp(-(r0 - BS_prime)**2 / (2 * dq**2))
    # remainder_weighted_integral = -(cutoff_weighted_integral)
    #
    # remainder_center = remainder_weighted_integral / remainder_integral
    #                  = remainder_weighted_integral / (1 - cutoff_integral)
    #                  = -cutoff_weighted_integral / (1 - cutoff_integral)
    # then new_center *  = r0 - cutoff_weighted_integral / shadow_factor
    # but the cutoff_weight = shadow_factor and total_weight = 1.0, so:
    #
    ## cutoff_weighted_integral_outside = -1.0/(np.sqrt(2.0 * np.pi) * dq[outside_mask]**3) * np.exp(-(r0[outside_mask] - BS_prime)**2 / (2 * dq[outside_mask]**2))

    # but noticing that the expression for cutoff_weighted_integral_inside is the same numerically
    # (swapping positions of r0 and BS_prime has no effect) then this gets easier:

    cutoff_weighted_integral = np.sqrt(v_d / (2.0 * np.pi)) * np.exp(-(r0 - BS_prime) ** 2 / (2 * v_d))
    r0_mean += cutoff_weighted_integral / shadow_factor

    meanTheta = np.arctan2(r0_mean, L2) / 2.0  # remember to convert L2 to cm from meters
    data.meanQ = (4 * np.pi / wavelength) * np.sin(meanTheta)
    # TODO: shadow factor is calculated, but shouldn't the normalization to solid angle
    # include the reduction from the shadow factor?  This will greatly increase the intensity
    # of pixels near or below the beam stop!
    data.shadow_factor = shadow_factor
    return data


def calculateDQ_IGOR(data, inQ, del_r=None):
    """
    Add the dQ column to the data, based on slit apertures and gravity
    r_dist is the real-space distance from ctr of detector to QxQy pixel location

    From `NCNR_Utils.ipf` (Steve R. Kline) in which the math is in turn from:

    | D.F.R Mildner, J.G. Barker & S.R. Kline J. Appl. Cryst. (2011). 44, 1127-1129.
    | *The effect of gravity on the resolution of small-angle neutron diffraction peaks*
    | [ doi:10.1107/S0021889811033322 ]

    | J. Appl. Cryst. (1995). 28, 105-114
    | https://doi.org/10.1107/S0021889894010095 (Cited by 90)
    | Instrumental Smearing Effects in Radially Symmetric Small-Angle Neutron Scattering by Numerical and Analytical Methods
    | J. G. Barker and J. S. Pedersen

    **Inputs**

    data (sans2d): data in

    del_r (float): width of circular slice in realspace (cm)

    **Returns**

    output (sans2d): data in with dQ column filled in

    2017-06-16  Brian Maranville
    """
    from scipy.special import gammaln, gammainc, erf

    G = 981.  # !    ACCELERATION OF GRAVITY, CM/SEC^2
    vz_1 = 3.956e5  # velocity [cm/s] of 1 A neutron
    # the detector pixel is square, so correct for phi
    DDet = data.metadata["det.pixelsizex"]
    if del_r is None:
        del_r = DDet

    apOff = data.metadata["resolution.ap2Off"]
    sampleOff = data.metadata["sample.position"]
    S1 = data.metadata["resolution.ap1"] * 0.5  # convert to radius, already cm
    S2 = data.metadata["resolution.ap2"] * 0.5  # to radius
    # no need to subtract apOff below - this is done in device model
    # but for comparison with IGOR, leave it in:
    L1 = data.metadata["resolution.ap12dis"] - apOff
    L2 = data.metadata["det.dis"] + sampleOff + apOff
    LP = 1.0 / (1.0 / L1 + 1.0 / L2)

    BS = data.metadata['det.bstop'] / 2.0  # diameter to radius, already in cm
    LB = 20.1 + 1.61 * BS  # empirical formula from NCNR_Utils.ipf, line 123 in "getResolution"
    BS_prime = BS + (BS * LB / (L2 - LB))  # adding triangular shadow from LB to L2

    lambda0 = data.metadata["resolution.lmda"]  # 15
    labmdaWidth = data.metadata["resolution.dlmda"]  # 0.236

    # these are defined in the IGOR code, but never get used therein...
    ##a2 = S1*L2/L1 + S2*(L1+L2)/L1
    ##q_small = 2.0*np.pi*(BS_prime-a2)*(1.0-lambdaWidth)/(lambda*L2)
    LP = 1.0 / (1.0 / L1 + 1.0 / L2)
    v_lambda = labmdaWidth ** 2 / 6.0

    if 'LENS' in data.metadata['run.guide'].upper():
        # NOTE: this might need adjustment.  Ticket #677 filed in trac to change to:
        # v_b = 0.25*(S1*L2/L1)**2 +0.25*(2/3)*(labmdaWidth)**2*(S2*L2/LP)**2
        v_b = 0.25 * (S1 * L2 / L1) ** 2 + 0.25 * (2 / 3) * (labmdaWidth / lambda0) ** 2 * (
                    S2 * L2 / LP) ** 2  # correction to 2nd term
    else:
        v_b = 0.25 * (S1 * L2 / L1) ** 2 + 0.25 * (S2 * L2 / LP) ** 2  # original form

    v_d = (
                      DDet / 2.3548) ** 2 + del_r ** 2 / 12.0  # the 2.3548 is a conversion from FWHM->Gauss, see https://mathworld.wolfram.com/GaussianFunction.html
    vz = vz_1 / lambda0
    yg = 0.5 * G * L2 * (L1 + L2) / vz ** 2
    # IGOR getResolution: the 2007 factor-of-2 correction (B. Hammouda) was
    # removed in 2022 (JGB), so v_g = 2*yg^2*v_lambda
    v_g = (2.0 * yg ** 2 * v_lambda)

    r0 = L2 * np.tan(2.0 * np.arcsin(lambda0 * inQ / (4.0 * np.pi)))
    delta = 0.5 * (BS_prime - r0) ** 2 / v_d

    # if (r0 < BS_prime):
    #    inc_gamma=np.exp(gammaln(1.5))*(1-gammainc(1.5,delta))
    # else:
    #    inc_gamma=np.exp(gammaln(1.5))*(1+gammainc(1.5,delta))
    inc_gamma = np.ones_like(r0)
    r0_less = (r0 < BS_prime)
    r0_more = (r0 >= BS_prime)
    inc_gamma[r0_less] = np.exp(gammaln(1.5)) * (1 - gammainc(1.5, delta[r0_less]))
    inc_gamma[r0_more] = np.exp(gammaln(1.5)) * (1 + gammainc(1.5, delta[r0_more]))

    fSubS = 0.5 * (1.0 + erf((r0 - BS_prime) / np.sqrt(2.0 * v_d)))
    # if (fSubS <= 0.0):
    #    fSubS = 1.e-10
    fSubS[fSubS <= 0.0] = 1.e-10

    fr = 1.0 + np.sqrt(v_d) * np.exp(-1.0 * delta) / (r0 * fSubS * np.sqrt(2.0 * np.pi))
    fv = inc_gamma / (fSubS * np.sqrt(np.pi)) - r0 ** 2 * (fr - 1.0) ** 2 / v_d

    rmd = fr * r0
    v_r1 = v_b + fv * v_d + v_g

    rm = rmd + 0.5 * v_r1 / rmd
    v_r = v_r1 - 0.5 * (v_r1 / rmd) ** 2
    # if (v_r < 0.0):
    #    v_r = 0.0
    v_r[v_r < 0.0] = 0.0

    QBar = (4.0 * np.pi / lambda0) * np.sin(0.5 * np.arctan(rm / L2))
    SigmaQ = QBar * np.sqrt(v_r / rmd ** 2 + v_lambda)

    return QBar, SigmaQ, fSubS


def calculate_Q(X, Y, Z, q0):
    r"""
    Detector pixels in SAS measurements have a small $q_z$ component.

    Using the definition $q = k_f - k_i$ with the beam along $z$ then::

        k_i = 2 pi/lambda_i [0, 0, 1]
        k_f = 2 pi/lambda_f [sin 2theta cos phi, sin 2theta sin phi, cos 2theta]

    Assume elastic scattering so $\lambda_i = \lamda_f = \lambda$. Therefore::

        q_x = 2 pi/lambda (sin 2theta cos phi)
            = 4 pi/lambda sin theta cos theta cos phi
            = |q| cos theta cos phi
        q_y = 2 pi/lambda (sin 2theta sin phi)
            = 4 pi/lambda sin theta cos theta sin phi
            = |q| cos theta sin phi
        q_z = 2 pi/lambda (1 - cos 2theta)
            = 4 pi/lambda sin^2 theta = |q| sin theta

    Matches IGOR (CircSectAve.ipf): theta = 0.5*atan(r/sdd), q = 4 pi/lambda sin(theta).
    The previous small-angle form (theta = 0.5*r/Z, q = q0*theta) overestimated
    q by several percent at large r, shifting pixels into the wrong Q bins.
    """
    r = np.sqrt(X ** 2 + Y ** 2)
    theta = 0.5 * np.arctan2(r, Z)
    q = q0 * np.sin(theta)
    phi = np.arctan2(Y, X)
    qx = q * np.cos(theta) * np.cos(phi)
    qy = q * np.cos(theta) * np.sin(phi)
    qz = q * np.sin(theta)

    return r, theta, q, phi, qx, qy, qz


def FX(xx, sx3, xcenter, sx):
    return sx3 * np.tan((xx - xcenter) * sx / sx3)


def generate_transmission(in_beam, empty_beam, integration_box=None, auto_integrate=True, margin=5):
    if auto_integrate and empty_beam:
        height, x, y, width_x, width_y = moments(empty_beam.data.x)
        center_x = x + 0.5
        center_y = y + 0.5

        xmin = int(max(0, np.floor(center_x - width_x * 2.0) - margin))
        xmax = int(min(empty_beam.data.shape[0], np.ceil(center_x + width_x * 2.0) + margin))
        ymin = int(max(0, np.floor(center_y - width_y * 2.0) - margin))
        ymax = int(min(empty_beam.data.shape[1], np.ceil(center_y + width_y * 2.0) + margin))

    else:
        xmin, xmax, ymin, ymax = map(int, integration_box)

    I_in_beam = np.sum(in_beam.data[xmin:xmax + 1, ymin:ymax + 1])
    I_empty_beam = np.sum(empty_beam.data[xmin:xmax + 1, ymin:ymax + 1]) if empty_beam else I_in_beam

    ratio = I_in_beam / I_empty_beam
    result = Parameters(OrderedDict([
        ("factor", ratio.x),
        ("factor_variance", ratio.variance),
        ("factor_err", np.sqrt(ratio.variance)),
        ("run.configuration", in_beam.metadata['run.configuration']),
        ("sample.description", in_beam.metadata['sample.description']),
        ('sample.GroupID', in_beam.metadata['sample.GroupID']),
        ('sample.localID', in_beam.metadata['sample.localID']),
        ('reduction.openbeam.description', empty_beam.metadata['sample.description'] if empty_beam else "None"),
        ('reduction.openbeam.filename', empty_beam.metadata['run.filename'] if empty_beam else "None"),
        ('reduction.openbeam.GroupID', empty_beam.metadata['sample.GroupID'] if empty_beam else "None"),
        ('reduction.openbeam.localID', empty_beam.metadata['sample.localID'] if empty_beam else "None"),
        ("det.des_dis", in_beam.metadata['det.des_dis']),
        ("resolution.lmda", in_beam.metadata['resolution.lmda']),
        ("run.guide", in_beam.metadata['run.guide']),
        ("box_used", {"xmin": xmin, "xmax": xmax, "ymin": ymin, "ymax": ymax})
    ]))

    return result