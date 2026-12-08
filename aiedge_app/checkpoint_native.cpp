// Compile the same accounting engine with additional state I/O. The ordinary
// engine build remains the interpretation fingerprint for existing meters.
#include "accounting_native.cpp"
#include <cstring>

namespace meter {
struct SavedFrame {
    uint32_t count, maskCount, clockBytes;
    double positions[16];
    unsigned char observed[16];
    char clock[128];
    int64_t tick;
};
struct SavedResult {
    int32_t available, current, status;
    int64_t anchor, through;
    double minimum, maximum, estimate;
};
struct SavedTracker {
    uint32_t version, bounded, offsetCount, trackedTurns;
    SavedFrame anchor, previous;
    int64_t offsets[128], turnOffset;
    SavedResult result, published;
    double highestEstimate;
};

struct CheckpointCodec {
    static void writeFrame(const RevolutionObservation& frame, SavedFrame& saved) {
        saved.count=frame.positions.size();
        saved.maskCount=frame.observed.size();
        saved.clockBytes=frame.clockId.size();
        std::copy(frame.positions.begin(),frame.positions.end(),saved.positions);
        std::copy(frame.observed.begin(),frame.observed.end(),saved.observed);
        std::copy(frame.clockId.begin(),frame.clockId.end(),saved.clock);
        saved.tick=frame.captureUs;
    }
    static bool readFrame(const SavedFrame& saved, RevolutionObservation& frame) {
        if (!saved.count || saved.count>16 || (saved.maskCount && saved.maskCount!=saved.count) ||
            !saved.clockBytes || saved.clockBytes>128 || saved.tick<0) return false;
        frame.positions.assign(saved.positions,saved.positions+saved.count);
        frame.observed.assign(saved.observed,saved.observed+saved.maskCount);
        frame.clockId.assign(saved.clock,saved.clockBytes);
        frame.captureUs=saved.tick;
        return std::all_of(frame.observed.begin(),frame.observed.end(),[](unsigned char x){return x<=1;});
    }
    static void writeResult(const CumulativeResult& value, SavedResult& saved) {
        saved.available=value.available; saved.current=value.current; saved.status=int(value.status);
        saved.anchor=value.anchorUs; saved.through=value.throughUs;
        saved.minimum=value.minimumFt3; saved.maximum=value.maximumFt3; saved.estimate=value.estimatedFt3;
    }
    static bool readResult(const SavedResult& saved, CumulativeResult& value) {
        if (saved.available!=1 || (saved.current!=0 && saved.current!=1) ||
            saved.status<int(Status::Invalid) || saved.status>int(Status::Estimated) ||
            saved.anchor<0 || saved.through<saved.anchor || !std::isfinite(saved.minimum) ||
            saved.minimum<0 || std::isnan(saved.maximum) || saved.maximum<saved.minimum ||
            std::isinf(saved.estimate)) return false;
        value.available=true; value.current=saved.current; value.status=Status(saved.status);
        value.anchorUs=saved.anchor; value.throughUs=saved.through;
        value.minimumFt3=saved.minimum; value.maximumFt3=saved.maximum; value.estimatedFt3=saved.estimate;
        return true;
    }
    static bool write(const RevolutionCumulative& engine, SavedTracker& saved) {
        const auto& branch=engine.tracker;
        if (!engine.current().available) return false;
        saved.version=1; saved.bounded=branch.bounded;
        if (branch.bounded) {
            writeFrame(branch.anchor,saved.anchor); writeFrame(branch.previous,saved.previous);
            saved.offsetCount=branch.offsets.size();
            std::copy(branch.offsets.begin(),branch.offsets.end(),saved.offsets);
        } else {
            const auto& unbounded=branch.unbounded;
            writeFrame(unbounded.anchor,saved.anchor); writeFrame(unbounded.previous,saved.previous);
            saved.trackedTurns=unbounded.trackedTurns; saved.turnOffset=unbounded.turnOffset;
        }
        writeResult(branch.current(),saved.result); writeResult(engine.published,saved.published);
        saved.highestEstimate=engine.highestEstimate;
        return true;
    }
    static bool read(const SavedTracker& saved, RevolutionCumulative& engine) {
        auto& branch=engine.tracker;
        RevolutionObservation anchor, previous;
        CumulativeResult current, published;
        if (saved.version!=1 || saved.bounded!=unsigned(branch.bounded) ||
            !readFrame(saved.anchor,anchor) || !readFrame(saved.previous,previous) ||
            !engine.resolver.full(anchor) || !engine.resolver.accepts(anchor) ||
            !engine.resolver.accepts(previous) || anchor.clockId!=previous.clockId ||
            !readResult(saved.result,current) || !readResult(saved.published,published) ||
            current.anchorUs!=anchor.captureUs || current.throughUs!=previous.captureUs ||
            published.anchorUs!=current.anchorUs || published.throughUs!=current.throughUs ||
            published.current!=current.current || std::isinf(saved.highestEstimate)) return false;
        if (branch.bounded) {
            if (!saved.offsetCount || saved.offsetCount>128 ||
                !std::is_sorted(saved.offsets,saved.offsets+saved.offsetCount) ||
                std::adjacent_find(saved.offsets,saved.offsets+saved.offsetCount)!=saved.offsets+saved.offsetCount) return false;
            branch.offsets=std::set<int64_t>(saved.offsets,saved.offsets+saved.offsetCount);
            branch.anchor=std::move(anchor); branch.previous=std::move(previous); branch.result=current;
        } else {
            if (saved.trackedTurns>1 || saved.offsetCount) return false;
            auto& unbounded=branch.unbounded;
            unbounded.anchor=std::move(anchor); unbounded.previous=std::move(previous);
            unbounded.trackedTurns=saved.trackedTurns; unbounded.turnOffset=saved.turnOffset; unbounded.result=current;
        }
        engine.published=published; engine.highestEstimate=saved.highestEstimate;
        return true;
    }
};
}
API size_t aiedge_checkpoint_size(){return sizeof(meter::SavedTracker);}
API int aiedge_checkpoint_write(void* opaque, void* data, size_t size) {
    if (!opaque || !data || size!=sizeof(meter::SavedTracker)) return 0;
    meter::SavedTracker saved;
    std::memset(&saved,0,sizeof(saved));
    if (!meter::CheckpointCodec::write(static_cast<AccountingHandle*>(opaque)->tracker,saved)) return 0;
    std::memcpy(data,&saved,size); return 1;
}
API int aiedge_checkpoint_read(void* opaque, const void* data, size_t size) {
    if (!opaque || !data || size!=sizeof(meter::SavedTracker)) return 0;
    meter::SavedTracker saved;
    std::memcpy(&saved,data,size);
    try {return meter::CheckpointCodec::read(saved,static_cast<AccountingHandle*>(opaque)->tracker);}
    catch (...) {return 0;}
}
