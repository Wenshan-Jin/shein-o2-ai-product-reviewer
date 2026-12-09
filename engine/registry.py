"""规则注册表：rule_id+version → operator 名与处理函数。"""
from __future__ import annotations

from . import handlers_core as HC
from . import handlers_rest as HR

# operator 名对齐 07 的划分，便于台账写 shared_capabilities
OPERATORS = {
    ("B001", "3.0"): ("b001", HC.handle_b001),
    ("B001", "3.1"): ("b001", HC.handle_b001),
    ("R001", "3.0"): ("outer_boundary", HR.handle_outer_boundary),
    ("R002", "3.0"): ("faces", HR.handle_faces),
    ("R003", "3.0"): ("numbered_pages", HR.handle_numbered_pages),
    ("R004", "3.0"): ("tag_link", HR.handle_tag_link),
    ("R005", "3.0"): ("occlusion_supplement", HC.handle_occlusion_supplement),
    ("R006", "3.0"): ("actual_photo", HR.handle_actual_photo),
    ("R007", "3.0"): ("declared_model", HR.handle_declared_model),
    ("R008", "3.0"): ("bundle_set", HR.handle_bundle_set),
    ("R009", "3.0"): ("unique_serial", HR.handle_unique_serial),
    ("R010", "3.0"): ("primary_model", HC.handle_primary_model),
    ("R011", "3.0"): ("replacement", HR.handle_replacement),
    ("R012", "3.0"): ("strict_model", HR.handle_strict_model),
    ("R013", "3.0"): ("material_id", HR.handle_material_id),
    ("R014", "3.0"): ("batch_format", HC.handle_batch_format),
    ("R015", "3.0"): ("positive_pieces", HR.handle_positive_pieces),
    ("R016", "3.0"): ("https_host", HR.handle_https_host),
    ("R017", "3.0"): ("dates_order", HR.handle_dates_order),
    ("R018", "3.0"): ("bilingual_names", HR.handle_bilingual_names),
    ("R019", "3.0"): ("model_front", HR.handle_model_front),
    ("R020", "3.0"): ("serial_body", HR.handle_serial_body),
    ("R021", "3.0"): ("same_label", HC.handle_same_label),
    ("R022", "3.0"): ("tag_size", HR.handle_tag_size),
    ("R023", "3.0"): ("opening_cut", HR.handle_opening_cut),
    ("R024", "3.0"): ("upper_half", HR.handle_upper_half),
    ("R025", "3.0"): ("hollow_circle", HR.handle_hollow_circle),
    ("R026", "3.0"): ("triangle_dot", HC.handle_triangle_dot),
    ("R027", "3.0"): ("mark_order", HR.handle_mark_order),
    ("R028", "3.0"): ("color_dot", HR.handle_color_dot),
    ("R029", "3.0"): ("star_count", HR.handle_star_count),
    ("R030", "3.0"): ("relative_height", HR.handle_relative_height),
    ("R031", "3.0"): ("fixed_warning", HR.handle_fixed_warning),
    ("R032", "3.0"): ("contradictory_copy", HR.handle_contradictory_copy),
    ("R033", "3.0"): ("assembly_order", HR.handle_assembly_order),
    ("R034", "3.0"): ("storage_disassembly", HR.handle_storage_disassembly),
    ("R035", "3.0"): ("language_key_sentence", HC.handle_language_key_sentence),
    ("R036", "3.0"): ("negation", HR.handle_negation),
    ("R037", "3.0"): ("capacity", HR.handle_capacity),
    ("R038", "3.0"): ("weight_order", HR.handle_weight_order),
    ("R039", "3.0"): ("height_range", HR.handle_height_range),
    ("R040", "3.0"): ("fill_percent", HR.handle_fill_percent),
    ("R041", "3.0"): ("two_face_weight", HC.handle_two_face_weight),
    ("R042", "3.0"): ("production_plus_days", HR.handle_production_plus_days),
    ("R043", "3.0"): ("certificate_id", HR.handle_certificate_id),
    ("R044", "3.0"): ("certificate_dates", HR.handle_certificate_dates),
    ("R045", "3.0"): ("certificate_models", HR.handle_certificate_models),
    ("R046", "3.0"): ("void_mark", HR.handle_void_mark),
    ("R047", "3.0"): ("document_version", HR.handle_document_version),
    ("R048", "3.0"): ("withdrawal", HC.handle_withdrawal),
    ("R049", "3.0"): ("three_sources", HR.handle_three_sources),
    ("R050", "3.0"): ("component_pairs", HC.handle_component_pairs),
    ("R051", "3.0"): ("batch_range", HR.handle_batch_range),
    ("R052", "3.0"): ("model_spec", HR.handle_model_spec),
    ("R053", "3.0"): ("cross_anchor", HR.handle_cross_anchor),
    ("R054", "3.0"): ("same_id_conflict", HR.handle_same_id_conflict),
    ("R055", "3.0"): ("charger_scope", HC.handle_charger_scope),
    ("R056", "3.0"): ("quantity_scope", HC.handle_quantity_scope),
    ("R057", "3.0"): ("either_carrier", HR.handle_either_carrier),
    ("R058", "3.0"): ("production_prefix", HR.handle_production_prefix),
    ("R059", "3.0"): ("blue_conflict", HC.handle_blue_conflict),
    ("R060", "3.0"): ("small_unknown", HC.handle_small_unknown),
}


def resolve(rule_id: str, rule_version: str):
    key = (rule_id, rule_version)
    if key not in OPERATORS:
        raise KeyError(f"未注册规则 {rule_id} {rule_version}")
    return OPERATORS[key]

