// Runs the node's schedule step (node::TrainingAdvance) and phase names on lines from stdin, for schedule_test.py.
// Line in:  MIN PATIENCE GAIN FLOOR FOREVER L EXPERTS XPHASE  phase nscored best since work prev_best  score(-1 = none) naccepted e nstages
// Line out: phase nscored best since work prev_best | name of the new phase
#include <consensus/params.h>
#include <node/training.h>

#include <iostream>
#include <sstream>
#include <string>

int main()
{
    std::string line;
    while (std::getline(std::cin, line)) {
        std::istringstream in{line};
        Consensus::Params p{};
        long long forever, experts, score;
        node::TrainingState st;
        size_t nacc;
        int e, nstages;
        in >> p.training_plateau_min >> p.training_plateau_patience >> p.training_plateau_gain >> p.training_slm_floor >> forever >> p.training_epoch >> experts >> p.training_experts_phase
           >> st.phase >> st.nscored >> st.best >> st.since >> st.work >> st.prev_best >> score >> nacc >> e >> nstages;
        p.training_forever_height = int(forever);
        p.training_experts_height = int(experts);
        const auto r = node::TrainingAdvance(st, score < 0 ? std::nullopt : std::optional<uint64_t>(uint64_t(score)), nacc, e, p, nstages);
        std::cout << r.phase << ' ' << r.nscored << ' ' << r.best << ' ' << r.since << ' ' << r.work << ' ' << r.prev_best
                  << " | " << node::TrainingPhaseName(r.phase) << '\n';
    }
}
