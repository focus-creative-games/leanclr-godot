#include "metadata/aot_module.h"
#include "metadata/rt_metadata.h"

#include <cstdint>
#include <cstring>
#include <vector>
#ifdef __EMSCRIPTEN__
#include <emscripten/emscripten.h>
#define LEANCLR_GODOT_AOT_KEEPALIVE EMSCRIPTEN_KEEPALIVE
#else
#define LEANCLR_GODOT_AOT_KEEPALIVE
#endif

extern const leanclr::metadata::RtCalliBridge g_calli_bridges[];
extern const uint32_t g_calli_bridge_count;

#ifdef LEANCLR_GODOT_GAMEPLAY_AOT
extern leanclr::metadata::RtAotModulesData g_aot_modules_data;
#endif

extern "C" const char *leanclr_godot_aot_expected_sha256(const char *module_name);

typedef int32_t (*LeanclrGodotAotModuleFilterFn)(
		void *user_data,
		const char *module_name,
		const char *expected_sha256,
		uint32_t method_def_count);

struct LeanclrGodotAotFilterSummary {
	uint32_t linked_module_count;
	uint32_t active_module_count;
	uint32_t fallback_module_count;
	uint32_t active_method_def_count;
	uint32_t active_generic_count;
	uint32_t excluded_generic_count;
};

namespace {

static uint64_t s_aot_hit_count = 0;

// Persistent filtered registration tables passed to leanclr::metadata::AotModule::register_aot_modules.
// AotModule stores the raw pointers without deep-copying, so these must remain alive for the session.
static std::vector<const leanclr::metadata::RtAotModuleData *> s_active_modules;
static std::vector<leanclr::metadata::RtAotGenericMethodData> s_active_generics;
static leanclr::metadata::RtAotModulesData s_filtered_aot_modules{};

#ifdef LEANCLR_GODOT_GAMEPLAY_AOT
bool contains_module_name(const std::vector<const char *> &names, const char *target) {
	if (!target || !*target) {
		return false;
	}
	for (const char *name : names) {
		if (name && std::strcmp(name, target) == 0) {
			return true;
		}
	}
	return false;
}

bool type_identity_allowed(
		const leanclr::metadata::RtAotTypeIdentity &identity,
		const std::vector<const char *> &excluded_modules,
		LeanclrGodotAotModuleFilterFn ref_module_check,
		void *user_data,
		unsigned depth) {
	if (depth > 16) {
		return false;
	}
	if (identity.module_name && *identity.module_name) {
		if (contains_module_name(excluded_modules, identity.module_name)) {
			return false;
		}
		if (ref_module_check) {
			const char *expected = leanclr_godot_aot_expected_sha256(identity.module_name);
			if (!ref_module_check(user_data, identity.module_name, expected, 0)) {
				return false;
			}
		}
	}
	if (identity.argument_count > 0) {
		if (!identity.arguments) {
			return false;
		}
		for (uint32_t i = 0; i < identity.argument_count; ++i) {
			if (!type_identity_allowed(identity.arguments[i], excluded_modules, ref_module_check, user_data, depth + 1)) {
				return false;
			}
		}
	}
	return true;
}

bool type_identity_list_allowed(
		const leanclr::metadata::RtAotTypeIdentity *identities,
		uint32_t count,
		const std::vector<const char *> &excluded_modules,
		LeanclrGodotAotModuleFilterFn ref_module_check,
		void *user_data) {
	if (count == 0) {
		return true;
	}
	if (!identities) {
		return false;
	}
	for (uint32_t i = 0; i < count; ++i) {
		if (!type_identity_allowed(identities[i], excluded_modules, ref_module_check, user_data, 0)) {
			return false;
		}
	}
	return true;
}
#endif

} // namespace

extern "C" void leanclr_godot_aot_record_hit() {
	++s_aot_hit_count;
}

extern "C" LEANCLR_GODOT_AOT_KEEPALIVE uint64_t leanclr_godot_aot_hit_count() {
	return s_aot_hit_count + leanclr::metadata::AotModule::get_aot_execution_hit_count();
}

#ifndef LEANCLR_GODOT_HAS_DEMOLOGIC_COUNTERS
#if defined(__GNUC__) || defined(__clang__)
__attribute__((weak))
#endif
extern "C" bool leanclr_godot_aot_counters(uint64_t *, uint64_t *) {
	return false;
}
#endif

extern "C" const void *leanclr_godot_m1_modules() {
#ifdef LEANCLR_GODOT_GAMEPLAY_AOT
	return &g_aot_modules_data;
#else
	static const leanclr::metadata::RtAotModulesData data{ nullptr, 0, nullptr, 0, g_calli_bridges, g_calli_bridge_count };
	return &data;
#endif
}

extern "C" const void *leanclr_godot_build_aot_modules(
		int32_t disable_all,
		LeanclrGodotAotModuleFilterFn module_filter,
		LeanclrGodotAotModuleFilterFn ref_module_check,
		void *user_data,
		LeanclrGodotAotFilterSummary *out_summary) {
	s_aot_hit_count = 0;
	s_active_modules.clear();
	s_active_generics.clear();
	s_filtered_aot_modules = leanclr::metadata::RtAotModulesData{
		nullptr,
		0,
		nullptr,
		0,
		g_calli_bridges,
		g_calli_bridge_count,
	};

	LeanclrGodotAotFilterSummary summary{};

#ifdef LEANCLR_GODOT_GAMEPLAY_AOT
	summary.linked_module_count = g_aot_modules_data.module_count;
	if (!disable_all) {
		std::vector<const char *> active_names;
		std::vector<const char *> excluded_names;
		active_names.reserve(g_aot_modules_data.module_count);
		excluded_names.reserve(g_aot_modules_data.module_count);
		s_active_modules.reserve(g_aot_modules_data.module_count);

		for (uint32_t i = 0; i < g_aot_modules_data.module_count; ++i) {
			const leanclr::metadata::RtAotModuleData *mod = g_aot_modules_data.modules ? g_aot_modules_data.modules[i] : nullptr;
			if (!mod || !mod->module_name || !*mod->module_name) {
				continue;
			}
			const char *expected = leanclr_godot_aot_expected_sha256(mod->module_name);
			const bool keep = module_filter ? (module_filter(user_data, mod->module_name, expected, mod->method_def_entry_count) != 0) : true;
			if (keep) {
				s_active_modules.push_back(mod);
				active_names.push_back(mod->module_name);
				summary.active_method_def_count += mod->method_def_entry_count;
			} else {
				excluded_names.push_back(mod->module_name);
				++summary.fallback_module_count;
			}
		}

		// Preserve sorted key_hash ordering by filtering in original order.
		if (g_aot_modules_data.generic_method_entry_count > 0 && g_aot_modules_data.generic_method_entries) {
			s_active_generics.reserve(g_aot_modules_data.generic_method_entry_count);
			for (uint32_t i = 0; i < g_aot_modules_data.generic_method_entry_count; ++i) {
				const leanclr::metadata::RtAotGenericMethodData &entry = g_aot_modules_data.generic_method_entries[i];
				const bool def_active = contains_module_name(active_names, entry.definition_module);
				const bool class_args_ok = def_active &&
						type_identity_list_allowed(entry.class_arguments, entry.class_argument_count, excluded_names, ref_module_check, user_data);
				const bool method_args_ok = class_args_ok &&
						type_identity_list_allowed(entry.method_arguments, entry.method_argument_count, excluded_names, ref_module_check, user_data);
				if (method_args_ok) {
					s_active_generics.push_back(entry);
				} else {
					++summary.excluded_generic_count;
				}
			}
		}

		summary.active_module_count = static_cast<uint32_t>(s_active_modules.size());
		summary.active_generic_count = static_cast<uint32_t>(s_active_generics.size());

		s_filtered_aot_modules.modules = s_active_modules.empty() ? nullptr : s_active_modules.data();
		s_filtered_aot_modules.module_count = summary.active_module_count;
		s_filtered_aot_modules.generic_method_entries = s_active_generics.empty() ? nullptr : s_active_generics.data();
		s_filtered_aot_modules.generic_method_entry_count = summary.active_generic_count;
	} else {
		summary.fallback_module_count = g_aot_modules_data.module_count;
		summary.excluded_generic_count = g_aot_modules_data.generic_method_entry_count;
	}
#else
	(void)disable_all;
	(void)module_filter;
	(void)ref_module_check;
	(void)user_data;
#endif

	if (out_summary) {
		*out_summary = summary;
	}
	return &s_filtered_aot_modules;
}
