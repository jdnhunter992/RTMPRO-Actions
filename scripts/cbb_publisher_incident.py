"""Exact first-attempt publisher cancellations before capture, Dec. 19."""

CANCELLED_BUILD = {
    (2536, 50543108546, 155955208794),
    (2537, 50544124512, 155958424257),
    (2538, 50545251058, 155961943885),
    (2539, 50546115840, 155964640518),
    (2540, 50547145634, 155967862564),
    (2541, 50548254514, 155971358647),
}
REASON = "publisher_cancelled_before_capture"


def is_cancelled_gap(gap):
    return gap.get("reason") == REASON and (
        gap["sequence"], gap.get("run_id"), gap.get("job_id")
    ) in CANCELLED_BUILD
